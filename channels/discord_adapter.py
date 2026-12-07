"""
Helix Discord Adapter
discord.py 2.7.1 integration.
DMs + guild channel support. AllowList enforced. Slash commands intercepted.
V's emoji ⚡ used for acknowledgment reaction; ✅ or ❌ is added when an agent turn ends.
Status indicators: thinking... → working on it... → reply.
"""

import asyncio
import logging
import re
from pathlib import Path
from typing import Optional

import discord
from discord import Message, DMChannel, app_commands

from channels.base import ChannelAdapter, MessageHandler
from channels.slash_commands import handle_slash, parse_ask_command, wrap_agent_slash
from security.auth import AuthManager, is_owner_sender
from security.input_validator import sanitize_for_context
from security.secrets import get_secret
from core.config import get_config
from core.file_handler import validate_file, save_file, cleanup_file, build_file_context
from core.persona import guest_personas

logger = logging.getLogger("helix.discord")

DEBOUNCE_SECONDS = 1.5
V_EMOJI = "⚡"
DONE_EMOJI = "✅"
FAILED_EMOJI = "❌"
AGENT_ERROR_REPLY = "Something went wrong. Please try again."


def _derive_routing(is_private: bool, sender_id: str, channel_id: str) -> tuple[str, bool]:
    """Return (peer, is_shared). Shared contexts (guild channels, group DMs)
    key the session by channel so everyone there shares one conversation."""
    cfg = get_config()
    if is_private or cfg.session.guild_routing != "shared-channel":
        return sender_id, False
    return f"chan:{channel_id}", True


def _attribute(content: str, sender_name: str) -> str:
    """Prefix EVERY line with a sanitized speaker label so embedded
    "[Name]:" lines in message bodies cannot impersonate other speakers."""
    label = re.sub(r"[\[\]:]", "", sender_name).strip() or "user"
    return "\n".join(f"[{label}]: {line}" for line in content.splitlines() or [""])


async def _react_quietly(message: Message, emoji: str) -> None:
    """Add a status reaction. A missing reaction must never fail the turn."""
    try:
        await message.add_reaction(emoji)
    except Exception as e:
        logger.warning(f"Could not add {emoji} reaction: {e}")


class DiscordAdapter(ChannelAdapter):
    def __init__(self, handler: MessageHandler, auth: AuthManager, agent_loop, session_manager, audit_logger=None):
        super().__init__(handler)
        self.auth = auth
        self.agent_loop = agent_loop
        self.session_manager = session_manager
        self.audit_logger = audit_logger
        self._client: Optional[discord.Client] = None
        self._tree: Optional[app_commands.CommandTree] = None
        self._debounce_tasks: dict[str, asyncio.Task] = {}

    def _debounce_key(self, message: Message, sender_id: str, is_dm: bool) -> str:
        """Scope debounce by chat context so different conversations do not collide."""
        return self._chat_debounce_key(getattr(message.channel, "id", "unknown"), sender_id, is_dm)

    @staticmethod
    def _chat_debounce_key(channel_id, sender_id: str, is_dm: bool) -> str:
        if is_dm:
            return f"discord:dm:{sender_id}:{sender_id}"
        return f"discord:guild:{channel_id}:{sender_id}"

    async def start(self) -> None:
        token = get_secret("DISCORD_TOKEN")
        if not token:
            logger.warning("DISCORD_TOKEN not set — Discord disabled")
            return

        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        intents.guild_messages = True

        self._client = discord.Client(intents=intents)
        self._tree = app_commands.CommandTree(self._client)
        self._register_commands()

        @self._client.event
        async def on_ready():
            logger.info(f"Discord connected as {self._client.user} ({self._client.user.id})")
            try:
                synced = await self._tree.sync()
                logger.info(f"Synced {len(synced)} global application command(s)")
            except Exception as e:
                logger.error(f"Failed to sync application commands: {e}")

        @self._client.event
        async def on_message(message: Message):
            await self._on_message(message)

        asyncio.create_task(self._client.start(token))

    async def stop(self) -> None:
        if self._client:
            await self._client.close()

    async def send_message(self, recipient_id: str, text: str, **kwargs) -> None:
        """Send a DM to a user by snowflake ID. Raises on failure — callers
        (NotificationService) rely on the exception to report delivery
        truthfully; swallowing it here falsely confirms digest sends."""
        if not self._client:
            raise RuntimeError("Discord client not started")
        try:
            user = await self._client.fetch_user(int(recipient_id))
            dm = await user.create_dm()
            for part in self._split_message(text):
                await dm.send(part, suppress_embeds=True)
        except Exception as e:
            logger.error(f"Failed to send Discord DM to {recipient_id}: {e}")
            raise

    async def _send_to_channel(self, channel_obj, text: str) -> None:
        for part in self._split_message(text):
            await channel_obj.send(part, suppress_embeds=True)

    async def _on_message(self, message: Message) -> None:
        cfg = get_config()
        if not cfg.discord.enabled:
            return

        # Ignore self
        if message.author == self._client.user:
            return

        sender_id = str(message.author.id)
        sender_name = str(message.author.display_name)
        content = message.content or ""
        is_dm = isinstance(message.channel, DMChannel)

        # In guild channels, only respond if mentioned or in designated channel
        if not is_dm:
            channel_id = str(message.channel.id)
            guild_channels = cfg.discord.guild_channels
            # Explicit mention only — mentioned_in() is also true for @everyone/@here
            mentioned = self._client.user in message.mentions

            if guild_channels and channel_id not in guild_channels:
                return
            if cfg.discord.mention_only and not mentioned:
                return

            # Strip bot mention from content
            if mentioned:
                content = content.replace(f"<@{self._client.user.id}>", "").strip()
                content = content.replace(f"<@!{self._client.user.id}>", "").strip()

        if not content and not message.attachments:
            return

        # Auth check — before any reply, so unauthorized users get none
        deny_reason = self.auth.check_discord(sender_id)
        if deny_reason:
            logger.warning(f"Discord auth denied {sender_id}: {deny_reason}")
            return

        # Handle file attachments
        attachment_info = None
        if message.attachments:
            att = message.attachments[0]
            error = validate_file(att.filename, att.size)
            if error:
                await message.channel.send(error)
                return
            attachment_info = {"filename": att.filename, "attachment": att}

        # Audit log
        if self.audit_logger:
            self.audit_logger.log("message_received", channel="discord", sender_id=sender_id, sender_name=sender_name, content_preview=content[:200])

        # Debounce: a newer message from the same sender in the same chat
        # within the window supersedes the pending (or in-flight) one, which
        # is cancelled and dropped — earlier messages are not combined.
        debounce_key = self._debounce_key(message, sender_id, is_dm)
        if debounce_key in self._debounce_tasks:
            self._debounce_tasks[debounce_key].cancel()

        async def _process():
            try:
                await asyncio.sleep(DEBOUNCE_SECONDS)
                await self._process_message(message, content, sender_id, sender_name, is_dm, attachment_info)
            finally:
                # Only remove our own entry — a cancelled task must not pop
                # the newer task that replaced it.
                if self._debounce_tasks.get(debounce_key) is asyncio.current_task():
                    self._debounce_tasks.pop(debounce_key, None)

        task = asyncio.create_task(_process())
        self._debounce_tasks[debounce_key] = task

    async def _process_message(
        self,
        message: Message,
        content: str,
        sender_id: str,
        sender_name: str,
        is_dm: bool,
        attachment_info: Optional[dict] = None,
    ) -> None:
        # React to acknowledge
        try:
            await message.add_reaction(V_EMOJI)
        except Exception:
            pass

        channel = "discord_dm" if is_dm else "discord_guild"
        peer, is_shared = _derive_routing(is_dm, sender_id, str(message.channel.id))
        allow_bash = is_owner_sender(channel, sender_id)
        can_manage = (not is_shared) or is_owner_sender(channel, sender_id)

        # Ask-family commands get their own session namespace + persona
        persona = None
        if content.startswith("/"):
            parsed = parse_ask_command(content.split(None, 1)[0])
            if parsed:
                suffix, persona = parsed
                channel = f"{channel}:{suffix}"

        # ── Harness slash commands: instant response, no status indicators ──
        async def send_slash_reply(text: str) -> None:
            try:
                await message.remove_reaction(V_EMOJI, self._client.user)
            except Exception:
                pass
            parts = self._split_message(text)
            if is_dm:
                for part in parts:
                    await self._send_to_channel(message.channel, part)
            else:
                await message.channel.send(parts[0], suppress_embeds=True)
                for part in parts[1:]:
                    await message.channel.send(part, suppress_embeds=True)
            if self.audit_logger:
                self.audit_logger.log("message_sent", channel="discord", sender_id=sender_id, content_preview=text[:200])

        if content.startswith("/"):
            handled = await handle_slash(
                content, channel, peer,
                self.session_manager, self.agent_loop,
                send_slash_reply,
                allow_bash=allow_bash,
                can_manage_session=can_manage,
            )
            if handled:
                return
            # Agent-handled slash: wrap with framing
            content = wrap_agent_slash(content)

        # ── Injection check ──
        clean_content, warnings = sanitize_for_context(content)
        if warnings:
            for w in warnings:
                logger.warning(f"[INJECTION] Discord {sender_id}: {w}")
                if self.audit_logger:
                    self.audit_logger.log("injection_detected", channel="discord", sender_id=sender_id, warning=w, content_preview=content[:200])
            try:
                await message.remove_reaction(V_EMOJI, self._client.user)
            except Exception:
                pass
            await message.channel.send("⚠️ Message blocked: potential prompt injection detected.")
            return

        # Speaker attribution in shared sessions — the model needs to know
        # who is talking when several people share one conversation.
        if is_shared:
            clean_content = _attribute(clean_content, sender_name)

        # ── File attachment handling ──
        file_path = None
        if attachment_info:
            try:
                data = await attachment_info["attachment"].read()
                file_path = save_file(attachment_info["filename"], data)
                if file_path:
                    clean_content = build_file_context(file_path, clean_content)
                else:
                    await send_slash_reply("Failed to process the attached file. Please try again.")
                    return
            except Exception as e:
                logger.error(f"Discord file download error: {e}")
                await send_slash_reply("Failed to download the attached file. Please try again.")
                return

        # ── Status indicators: thinking... → working on it... → reply ──
        status_msg = None
        status_msg_disposed = False  # Track whether status_msg was edited/deleted
        try:
            status_msg = await message.channel.send("thinking...")
        except Exception:
            try:
                status_msg = await message.channel.send("thinking...")
            except Exception:
                pass

        # Native "V is typing..." indicator (refreshes every 9s — Discord expires after ~10s)
        stop_typing = asyncio.Event()

        async def _keep_typing() -> None:
            while not stop_typing.is_set():
                try:
                    await message.channel.trigger_typing()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(asyncio.shield(stop_typing.wait()), timeout=9.0)
                except asyncio.TimeoutError:
                    pass

        typing_task = asyncio.create_task(_keep_typing())

        # Switch to "working on it..." after 4 seconds
        async def _switch_status() -> None:
            await asyncio.sleep(4)
            if status_msg and not stop_typing.is_set():
                try:
                    await status_msg.edit(content="working on it...")
                except Exception:
                    pass

        switch_task = asyncio.create_task(_switch_status())

        async def send_reply(text: str) -> None:
            nonlocal status_msg_disposed
            try:
                await message.remove_reaction(V_EMOJI, self._client.user)
            except Exception:
                pass
            parts = self._split_message(text)
            if status_msg:
                try:
                    await status_msg.edit(content=parts[0])
                    status_msg_disposed = True
                except Exception:
                    # Edit failed — delete placeholder then send fresh
                    try:
                        await status_msg.delete()
                        status_msg_disposed = True
                    except Exception:
                        pass
                    if is_dm:
                        await self._send_to_channel(message.channel, parts[0])
                    else:
                        await message.channel.send(parts[0], suppress_embeds=True)
            else:
                if is_dm:
                    await self._send_to_channel(message.channel, parts[0])
                else:
                    await message.channel.send(parts[0], suppress_embeds=True)
            for part in parts[1:]:
                await message.channel.send(part, suppress_embeds=True)
            if self.audit_logger:
                self.audit_logger.log("message_sent", channel="discord", sender_id=sender_id, content_preview=text[:200])

        try:
            response_parts = []
            async for chunk in self.agent_loop.run(
                channel, peer, clean_content, allow_bash=allow_bash, persona=persona,
            ):
                response_parts.append(chunk)
            full_response = "".join(response_parts)
            if full_response.strip() and full_response.strip() != "NO_REPLY":
                await send_reply(full_response)
            else:
                # NO_REPLY: clean up silently
                try:
                    await message.remove_reaction(V_EMOJI, self._client.user)
                except Exception:
                    pass
                if status_msg:
                    try:
                        await status_msg.delete()
                        status_msg_disposed = True
                    except Exception:
                        pass
            # The agent loop reports its own failures as this reply, not an exception.
            finished_ok = full_response.strip() != AGENT_ERROR_REPLY
            await _react_quietly(message, DONE_EMOJI if finished_ok else FAILED_EMOJI)
        except Exception as e:
            logger.error(f"Agent loop error: {e}", exc_info=True)
            await send_reply(AGENT_ERROR_REPLY)
            await _react_quietly(message, FAILED_EMOJI)
        finally:
            stop_typing.set()
            typing_task.cancel()
            switch_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass
            try:
                await switch_task
            except asyncio.CancelledError:
                pass
            # Safety net: if status_msg was never disposed (e.g. delete failed silently),
            # make one final attempt to remove the placeholder
            if not status_msg_disposed and status_msg:
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            cleanup_file(file_path)

    # ── Native Discord slash commands (app_commands) ───────────────────────
    # These are thin wrappers: each one builds the equivalent text command
    # string and delegates to the *same* handle_slash() used by the text
    # "/command" path, so there is exactly one implementation of each
    # command's behavior. The text path keeps working unchanged as a fallback
    # (e.g. for DMs/clients where slash command propagation hasn't landed
    # yet, or for AGENT_COMMANDS which aren't registered natively).

    async def _run_native_command(self, interaction: discord.Interaction, command_str: str) -> None:
        cfg = get_config()
        if not cfg.discord.enabled:
            await interaction.response.send_message("Discord integration is disabled.", ephemeral=True)
            return

        sender_id = str(interaction.user.id)
        sender_name = str(interaction.user.display_name)
        # True 1:1 DM only — group DMs and guild channels are shared contexts.
        # guild_id (not .guild) is reliable for user-installed apps where the
        # bot is not a guild member.
        is_dm = interaction.guild_id is None and (
            interaction.channel is None
            or getattr(interaction.channel, "type", None) == discord.ChannelType.private
        )

        if interaction.guild_id is not None:
            channel_id = str(interaction.channel_id)
            guild_channels = cfg.discord.guild_channels
            if guild_channels and channel_id not in guild_channels:
                await interaction.response.send_message(
                    "This command isn't available in this channel.", ephemeral=True
                )
                return

        deny_reason = self.auth.check_discord(sender_id)
        if deny_reason:
            logger.warning(f"Discord auth denied {sender_id} (slash command): {deny_reason}")
            await interaction.response.send_message("You're not authorized to use this bot.", ephemeral=True)
            return

        # Native /stop does not pass through the text-message debounce, so
        # cancel this sender's pending/in-flight turn in this chat explicitly.
        if command_str.split(None, 1)[0].lower() == "/stop":
            pending = self._debounce_tasks.get(
                self._chat_debounce_key(interaction.channel_id, sender_id, is_dm)
            )
            if pending and not pending.done():
                pending.cancel()

        channel = "discord_dm" if is_dm else "discord_guild"
        peer, is_shared = _derive_routing(is_dm, sender_id, str(interaction.channel_id))
        allow_bash = is_owner_sender(channel, sender_id)
        can_manage = (not is_shared) or is_owner_sender(channel, sender_id)

        # Ask-family commands get their own session namespace + persona
        persona = None
        if command_str.startswith("/"):
            parsed = parse_ask_command(command_str.split(None, 1)[0])
            if parsed:
                suffix, persona = parsed
                channel = f"{channel}:{suffix}"

        if self.audit_logger:
            self.audit_logger.log(
                "message_received", channel="discord", sender_id=sender_id,
                sender_name=sender_name, content_preview=command_str[:200],
            )

        private_skill = command_str.split(None, 1)[0].lower() in {"/skill", "/skills"}
        await interaction.response.defer(thinking=True, ephemeral=private_skill)

        replied = False

        async def send_fn(text: str) -> None:
            nonlocal replied
            for part in self._split_message(text):
                await interaction.followup.send(part, suppress_embeds=True, ephemeral=private_skill)
                replied = True
            if self.audit_logger:
                self.audit_logger.log(
                    "message_sent", channel="discord", sender_id=sender_id, content_preview=text[:200]
                )

        try:
            handled = await handle_slash(
                command_str, channel, peer,
                self.session_manager, self.agent_loop,
                send_fn, allow_bash=allow_bash,
                can_manage_session=can_manage,
            )
            if not handled:
                # Agent-handled (e.g. ask-family): wrap, sanitize, then run with attribution.
                wrapped = wrap_agent_slash(command_str)
                wrapped, warnings = sanitize_for_context(wrapped)
                if warnings:
                    for w in warnings:
                        logger.warning(f"[INJECTION] Discord native {sender_id}: {w}")
                        if self.audit_logger:
                            self.audit_logger.log("injection_detected", channel="discord", sender_id=sender_id, warning=w, content_preview=command_str[:200])
                    await send_fn("⚠️ Message blocked: potential prompt injection detected.")
                    return
                if is_shared:
                    wrapped = _attribute(wrapped, sender_name)
                response_parts = []
                async for chunk in self.agent_loop.run(
                    channel, peer, wrapped, allow_bash=allow_bash, persona=persona,
                ):
                    response_parts.append(chunk)
                full = "".join(response_parts)
                if full.strip() and full.strip() != "NO_REPLY":
                    await send_fn(full)
            if not replied:
                # A deferred interaction stays on "thinking..." until a followup arrives.
                await interaction.followup.send("(no reply)", ephemeral=True)
        except Exception as e:
            logger.error(f"Native slash command error ({command_str!r}): {e}", exc_info=True)
            try:
                await interaction.followup.send("Something went wrong running that command.")
            except Exception:
                pass

    def _register_commands(self) -> None:
        tree = self._tree

        # Every command must explicitly opt in to being usable when the app is
        # installed to a user's profile (rather than added as a guild member),
        # and to being invoked outside a guild context (DMs, group DMs, or a
        # guild the bot itself isn't a member of). Without these decorators,
        # Discord defaults a command to guild-install-only — it silently won't
        # appear for a user-installed app anywhere the bot isn't already a member.
        def _everywhere(f):
            f = app_commands.allowed_installs(guilds=True, users=True)(f)
            f = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(f)
            return f

        async def _simple(interaction: discord.Interaction, command: str) -> None:
            await self._run_native_command(interaction, command)

        @tree.command(name="new", description="Start a new session")
        @_everywhere
        async def _cmd_new(interaction: discord.Interaction):
            await _simple(interaction, "/new")

        @tree.command(name="reset", description="Start a new session")
        @_everywhere
        async def _cmd_reset(interaction: discord.Interaction):
            await _simple(interaction, "/reset")

        @tree.command(name="clear", description="Clear session history")
        @_everywhere
        async def _cmd_clear(interaction: discord.Interaction):
            await _simple(interaction, "/clear")

        @tree.command(name="compact", description="Summarize and compress the current session history")
        @_everywhere
        async def _cmd_compact(interaction: discord.Interaction):
            await _simple(interaction, "/compact")

        @tree.command(name="status", description="Show session + model info")
        @_everywhere
        async def _cmd_status(interaction: discord.Interaction):
            await _simple(interaction, "/status")

        @tree.command(name="help", description="List available commands")
        @_everywhere
        async def _cmd_help(interaction: discord.Interaction):
            await _simple(interaction, "/help")

        @tree.command(name="session", description="Show active session details")
        @_everywhere
        async def _cmd_session(interaction: discord.Interaction):
            await _simple(interaction, "/session")

        @tree.command(name="memory", description="Show today's memory log")
        @_everywhere
        async def _cmd_memory(interaction: discord.Interaction):
            await _simple(interaction, "/memory")

        @tree.command(name="heartbeat", description="Trigger a heartbeat check")
        @_everywhere
        async def _cmd_heartbeat(interaction: discord.Interaction):
            await _simple(interaction, "/heartbeat")

        @tree.command(name="agent", description="Show this agent's identity")
        @_everywhere
        async def _cmd_agent(interaction: discord.Interaction):
            await _simple(interaction, "/agent")

        @tree.command(name="stop", description="Cancel any in-flight request for this session")
        @_everywhere
        async def _cmd_stop(interaction: discord.Interaction):
            await _simple(interaction, "/stop")

        async def _model_autocomplete(interaction: discord.Interaction, current: str):
            cfg = get_config()
            current = (current or "").lower()
            choices = [
                app_commands.Choice(name=f"{m.alias} ({m.tier}) — {m.description}"[:100], value=m.alias)
                for m in cfg.models.roster
                if current in m.alias.lower()
            ]
            return choices[:25]

        @tree.command(name="model", description="Switch or show the active model")
        @_everywhere
        @app_commands.describe(alias="Model alias (haiku/sonnet/opus) — leave empty to see current + options")
        @app_commands.autocomplete(alias=_model_autocomplete)
        async def _cmd_model(interaction: discord.Interaction, alias: Optional[str] = None):
            await _simple(interaction, f"/model {alias}" if alias else "/model")

        @tree.command(name="queue", description="Add a background task to the queue")
        @_everywhere
        @app_commands.describe(prompt="What should the agent work on in the background?")
        async def _cmd_queue(interaction: discord.Interaction, prompt: str):
            await _simple(interaction, f"/queue {prompt}")

        @tree.command(name="ask", description="Ask the agent a question and get an immediate reply")
        @_everywhere
        @app_commands.describe(question="What do you want to ask?")
        async def _cmd_ask(interaction: discord.Interaction, question: str):
            await _simple(interaction, f"/ask {question}")

        # ── Dynamic guest persona commands (/ask-usagi, /ask-chiikawa, ...) ──
        guests = guest_personas(Path(get_config().workspace_path) / "personas")

        def _make_guest_command(gname: str, display: str):
            @tree.command(name=f"ask-{gname}", description=f"Ask {display} (novelty persona)"[:100])
            @_everywhere
            @app_commands.describe(question="What do you want to ask?")
            async def _cmd_ask_guest(interaction: discord.Interaction, question: str):
                await self._run_native_command(interaction, f"/ask-{gname} {question}")

        for _gname, _gp in guests.items():
            _make_guest_command(_gname, _gp.display_name)

        reset_choices = [app_commands.Choice(name="main (/ask)", value="main")] + [
            app_commands.Choice(name=f"ask-{n}", value=n) for n in guests
        ]

        @tree.command(name="ask-reset", description="Reset an /ask persona session in this channel")
        @_everywhere
        @app_commands.describe(persona="Which ask session to reset")
        @app_commands.choices(persona=reset_choices)
        async def _cmd_ask_reset(
            interaction: discord.Interaction,
            persona: Optional[app_commands.Choice[str]] = None,
        ):
            if persona is None or persona.value == "main":
                await self._run_native_command(interaction, "/ask reset")
            else:
                await self._run_native_command(interaction, f"/ask-{persona.value} reset")

        # allowed_installs/allowed_contexts decorators don't work on subcommands
        # (a Discord API limitation) — must be set on the Group itself instead.
        tasks_group = app_commands.Group(
            name="tasks",
            description="Manage the background task queue",
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )

        @tasks_group.command(name="status", description="Show task queue status")
        async def _tasks_status(interaction: discord.Interaction):
            await _simple(interaction, "/tasks")

        @tasks_group.command(name="clear", description="Remove completed/errored tasks")
        async def _tasks_clear(interaction: discord.Interaction):
            await _simple(interaction, "/tasks clear")

        @tasks_group.command(name="cancel", description="Cancel a pending task")
        @app_commands.describe(task_id="The task ID shown in /tasks status")
        async def _tasks_cancel(interaction: discord.Interaction, task_id: str):
            await _simple(interaction, f"/tasks cancel {task_id}")

        tree.add_command(tasks_group)

        @tree.command(name="skills", description="List workspace skills (owner only)")
        @_everywhere
        async def _cmd_skills(interaction: discord.Interaction):
            await _simple(interaction, "/skills")

        @tree.command(name="skill", description="Preview or create a workspace skill (owner only)")
        @_everywhere
        @app_commands.describe(request="Skill ID to preview, or new <name> to create")
        async def _cmd_skill(interaction: discord.Interaction, request: str):
            await _simple(interaction, f"/skill {request}")

        @tree.command(name="jobs", description="Job monitor summary and management")
        @_everywhere
        @app_commands.describe(action="Optional action to take", job_id="Job ID for the action")
        @app_commands.choices(action=[
            app_commands.Choice(name="dismiss", value="dismiss"),
            app_commands.Choice(name="interested", value="interested"),
            app_commands.Choice(name="applied", value="applied"),
        ])
        async def _cmd_jobs(
            interaction: discord.Interaction,
            action: Optional[app_commands.Choice[str]] = None,
            job_id: Optional[int] = None,
        ):
            cmd_str = "/jobs"
            if action:
                cmd_str += f" {action.value}"
            if job_id is not None:
                cmd_str += f" {job_id}"
            await _simple(interaction, cmd_str)

"""
Helix Telegram Adapter
python-telegram-bot async polling.
DM + group chat support. Typing indicator while processing. Slash commands intercepted.
File attachments supported (documents and photos).
"""

import asyncio
import logging
import re
from typing import Optional

from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes
from telegram.constants import ChatAction

from channels.base import ChannelAdapter
from channels.base import MessageHandler as HelixMessageHandler
from channels.slash_commands import handle_slash, wrap_agent_slash
from security.auth import AuthManager, is_owner_sender
from security.input_validator import sanitize_for_context
from security.secrets import get_secret
from core.config import get_config
from core.file_handler import validate_file, save_file, cleanup_file, build_file_context

logger = logging.getLogger("helix.telegram")

DEBOUNCE_SECONDS = 1.5


class TelegramAdapter(ChannelAdapter):
    def __init__(self, handler: HelixMessageHandler, auth: AuthManager, agent_loop, session_manager, audit_logger=None):
        super().__init__(handler)
        self.auth = auth
        self.agent_loop = agent_loop
        self.session_manager = session_manager
        self.audit_logger = audit_logger
        self._app = None
        self._debounce_tasks: dict[str, asyncio.Task] = {}

    def _debounce_key(self, update: Update, user_id: int) -> str:
        """Scope debounce by Telegram chat so different chats do not collide."""
        chat_id = getattr(getattr(update, "effective_chat", None), "id", "unknown")
        return f"telegram:{chat_id}:{user_id}"

    async def start(self) -> None:
        token = get_secret("TELEGRAM_TOKEN")
        if not token:
            logger.warning("TELEGRAM_TOKEN not set — Telegram disabled")
            return

        self._app = ApplicationBuilder().token(token).build()
        self._app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._on_message)
        )
        # Also handle /commands as text (Telegram sends them as COMMAND type)
        self._app.add_handler(
            MessageHandler(filters.COMMAND, self._on_command)
        )
        # Handle file attachments
        self._app.add_handler(
            MessageHandler(filters.Document.ALL, self._on_document)
        )
        self._app.add_handler(
            MessageHandler(filters.PHOTO, self._on_photo)
        )

        await self._app.initialize()
        await self._app.start()
        asyncio.create_task(self._app.updater.start_polling())
        logger.info("Telegram adapter started (polling)")

    async def stop(self) -> None:
        if self._app:
            await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()

    async def send_message(self, recipient_id: str, text: str, **kwargs) -> None:
        """Send a message to a chat. Raises on failure, like the Discord
        adapter — NotificationService relies on the exception to report
        delivery truthfully."""
        if not self._app:
            raise RuntimeError("Telegram bot not started")
        try:
            for part in self._split_message(text):
                await self._app.bot.send_message(
                    chat_id=int(recipient_id),
                    text=part,
                    parse_mode=None,  # Plain text to avoid markdown parse errors
                )
        except Exception as e:
            logger.error(f"Telegram send error to {recipient_id}: {e}")
            raise

    def _normalize_command(self, content: str) -> Optional[str]:
        """Strip a "@BotName" suffix from the command ("/help@MyBot" → "/help").
        Returns None when the command is addressed to a different bot."""
        m = re.match(r"(/[^\s@]+)@(\S+)", content)
        if not m:
            return content
        own = getattr(getattr(self._app, "bot", None), "username", None) if self._app else None
        if isinstance(own, str) and own and m.group(2).lower() != own.lower():
            return None
        return m.group(1) + content[m.end():]

    async def _on_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle Telegram /command messages."""
        if not update.message or not update.effective_user:
            return
        content = self._normalize_command(update.message.text or "")
        if content is None:
            return
        await self._handle_update(update, content)

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_user:
            return
        content = update.message.text or ""
        await self._handle_update(update, content)

    async def _on_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle file/document attachments."""
        if not update.message or not update.effective_user:
            return
        doc = update.message.document
        caption = update.message.caption or ""
        attachment_info = {
            "file_id": doc.file_id,
            "filename": doc.file_name or f"document_{doc.file_id[:8]}",
            "size": doc.file_size or 0,
        }
        await self._handle_update(update, caption, attachment_info=attachment_info)

    async def _on_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle photo attachments — use largest available resolution."""
        if not update.message or not update.effective_user:
            return
        photo = update.message.photo[-1]  # Largest resolution
        caption = update.message.caption or ""
        attachment_info = {
            "file_id": photo.file_id,
            "filename": f"photo_{photo.file_id[:8]}.jpg",
            "size": photo.file_size or 0,
        }
        await self._handle_update(update, caption, attachment_info=attachment_info)

    async def _handle_update(self, update: Update, content: str, attachment_info: Optional[dict] = None) -> None:
        cfg = get_config()
        if not cfg.telegram.enabled:
            return

        user = update.effective_user
        user_id = user.id
        sender_name = user.full_name or str(user_id)

        # Auth check
        deny_reason = self.auth.check_telegram(user_id)
        if deny_reason:
            logger.warning(f"Telegram auth denied {user_id}: {deny_reason}")
            return

        if not content and not attachment_info:
            return

        # Validate attachments only after auth, so unauthorized users get no reply
        if attachment_info:
            error = validate_file(attachment_info["filename"], attachment_info.get("size", 0))
            if error:
                await update.message.reply_text(error)
                return

        # Audit log
        if self.audit_logger:
            self.audit_logger.log("message_received", channel="telegram", sender_id=str(user_id), sender_name=sender_name, content_preview=content[:200])

        # Debounce: a newer message from the same sender in the same chat
        # supersedes the pending (or in-flight) one, which is cancelled and
        # dropped — earlier messages are not combined.
        debounce_key = self._debounce_key(update, user_id)
        if debounce_key in self._debounce_tasks:
            self._debounce_tasks[debounce_key].cancel()

        async def _process():
            try:
                await asyncio.sleep(DEBOUNCE_SECONDS)
                await self._process_message(update, content, user_id, sender_name, attachment_info)
            finally:
                # Only remove our own entry — a cancelled task must not pop
                # the newer task that replaced it.
                if self._debounce_tasks.get(debounce_key) is asyncio.current_task():
                    self._debounce_tasks.pop(debounce_key, None)

        task = asyncio.create_task(_process())
        self._debounce_tasks[debounce_key] = task

    async def _process_message(
        self,
        update: Update,
        content: str,
        user_id: int,
        sender_name: str,
        attachment_info: Optional[dict] = None,
    ) -> None:
        channel = "telegram"
        peer = str(user_id)
        allow_bash = is_owner_sender(channel, peer)

        # /ask gets its own session, separate from the main conversation
        if content and content.split(None, 1)[0].lower() == "/ask":
            channel = f"{channel}:ask"

        async def send_reply(text: str) -> None:
            try:
                for part in self._split_message(text):
                    await update.message.reply_text(part)
                if self.audit_logger:
                    self.audit_logger.log("message_sent", channel="telegram", sender_id=str(user_id), content_preview=text[:200])
            except Exception as e:
                logger.error(f"Telegram reply error: {e}")

        # Slash command?
        if content.startswith("/"):
            handled = await handle_slash(
                content, channel, peer,
                self.session_manager, self.agent_loop,
                send_reply,
                allow_bash=allow_bash,
            )
            if handled:
                return
            content = wrap_agent_slash(content)

        # Injection check
        clean_content, warnings = sanitize_for_context(content)
        if warnings:
            for w in warnings:
                logger.warning(f"[INJECTION] Telegram {user_id}: {w}")
                if self.audit_logger:
                    self.audit_logger.log("injection_detected", channel="telegram", sender_id=str(user_id), warning=w, content_preview=content[:200])
            await send_reply("⚠️ Message blocked: potential prompt injection detected.")
            return

        # ── File attachment handling ──
        file_path = None
        if attachment_info:
            try:
                tg_file = await self._app.bot.get_file(attachment_info["file_id"])
                data = bytes(await tg_file.download_as_bytearray())
                file_path = save_file(attachment_info["filename"], data)
                if file_path:
                    clean_content = build_file_context(file_path, clean_content)
                else:
                    await send_reply("Failed to process the attached file. Please try again.")
                    return
            except Exception as e:
                logger.error(f"Telegram file download error: {e}")
                await send_reply("Failed to download the attached file. Please try again.")
                return

        # Run agent loop with persistent typing indicator (refreshes every 4s — Telegram expires after ~5s)
        stop_typing = asyncio.Event()

        async def _keep_typing() -> None:
            while not stop_typing.is_set():
                try:
                    await update.message.reply_chat_action(ChatAction.TYPING)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(asyncio.shield(stop_typing.wait()), timeout=4.0)
                except asyncio.TimeoutError:
                    pass

        typing_task = asyncio.create_task(_keep_typing())
        try:
            response_parts = []
            async for chunk in self.agent_loop.run(channel, peer, clean_content, allow_bash=allow_bash):
                response_parts.append(chunk)
            full_response = "".join(response_parts)
            if full_response.strip() and full_response.strip() != "NO_REPLY":
                await send_reply(full_response)
        except Exception as e:
            logger.error(f"Agent loop error: {e}", exc_info=True)
            await send_reply("Something went wrong. Please try again.")
        finally:
            stop_typing.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass
            cleanup_file(file_path)

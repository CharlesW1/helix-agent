"""
Helix Slash Command Handler
Intercepts /commands before they reach the agent loop.
Harness-handled commands execute immediately without an LLM call.
Agent-handled commands get injected with special framing.
Custom commands loaded from ~/.helix/workspace/commands/*.md
"""

from pathlib import Path
from typing import Callable, Awaitable

from core.config import get_config
from core.persona import guest_personas
from core.skill_manager import create_skill, list_skills, read_skill


# ─── Harness-handled commands ─────────────────────────────────────────────────

HARNESS_COMMANDS = {
    "/new", "/reset", "/stop", "/model", "/status", "/help",
    "/clear", "/session", "/tasks", "/compact",
    "/memory", "/heartbeat", "/agent",
    "/queue", "/jobs", "/skills", "/skill",
}

# Module-level reference to the queue manager — set by main.py after startup
_queue_manager = None
_job_store = None

def set_queue_manager(qm) -> None:
    global _queue_manager
    _queue_manager = qm

def set_job_store(js) -> None:
    global _job_store
    _job_store = js

# Agent-handled: injected with special framing
AGENT_COMMANDS = {
    "/think", "/do", "/remember", "/forget", "/ask",
}

# Session-control commands gated to owners in shared (multi-user) sessions
MANAGE_COMMANDS = {"/new", "/reset", "/clear", "/compact", "/model"}

# Commands that expose private data (memory, every session, the task queue) or
# run Bash-enabled turns. Owner-only everywhere, like /jobs and /skills.
OWNER_ONLY_COMMANDS = {"/memory", "/session", "/tasks", "/heartbeat", "/queue"}


def _personas_dir() -> Path:
    return Path(get_config().workspace_path) / "personas"


def parse_ask_command(cmd: str):
    """
    Ask-family commands → (session_suffix, persona_name).
    "/ask" → ("ask", None); "/ask-usagi" → ("ask-usagi", "usagi") when usagi
    is a discovered guest persona. Non-ask or unknown guest → None.
    """
    cmd = cmd.lower()
    if cmd == "/ask":
        return ("ask", None)
    if cmd.startswith("/ask-"):
        name = cmd[len("/ask-"):]
        if name in guest_personas(_personas_dir()):
            return (f"ask-{name}", name)
    return None


async def handle_slash(
    command_str: str,
    channel: str,
    peer: str,
    session_manager,
    agent_loop,
    send_fn: Callable[[str], Awaitable[None]],
    allow_bash: bool = True,
    can_manage_session: bool = True,
) -> bool:
    """
    Process a slash command. Returns True if handled (suppress normal processing).
    send_fn is an async callable that sends a message back to the user.
    """
    parts = command_str.strip().split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    cfg = get_config()

    ask_parsed = parse_ask_command(cmd)
    # Ask-family commands are only honored when the caller has already
    # namespaced the channel for this exact suffix (e.g. "discord_guild:ask-usagi").
    # Discord does this for every ask-family command; Telegram only namespaces
    # bare "/ask", and the web adapter never namespaces at all — so on those
    # channels a discovered-but-non-namespaced ask command must NOT be treated
    # as ask-family (it falls through to the unknown-command reply below).
    ask_in_namespace = ask_parsed is not None and channel.endswith(":" + ask_parsed[0])
    is_ask_reset = ask_in_namespace and args.strip().lower() in ("reset", "new", "clear")

    # ── Owner gating for shared (multi-user) sessions ──────────────────────
    # "/model" with no args is read-only (it only displays the current model
    # + roster) — gate it only when args are present (an actual model switch).
    is_gated_manage_command = cmd in MANAGE_COMMANDS and not (cmd == "/model" and not args)
    if (is_gated_manage_command or is_ask_reset) and not can_manage_session:
        await send_fn("⛔ Only the owner can manage the shared session in this channel.")
        return True

    # allow_bash is the adapter's is_owner_sender() bit (see /jobs below).
    if cmd in OWNER_ONLY_COMMANDS and not allow_bash:
        await send_fn(f"⛔ The {cmd} command is owner-only.")
        return True

    # ── /ask[-persona] reset|new|clear — resets that dedicated session ─────
    # (channel is already namespaced by the caller for ask-family commands)
    if is_ask_reset:
        await session_manager.reset_session(channel, peer)
        await send_fn(f"{cmd.lstrip('/').capitalize()} session reset. Fresh start.")
        return True

    # ── /help ──────────────────────────────────────────────────────────────
    if cmd == "/help":
        # Guest ask-personas and the "/ask... reset" convenience line only
        # apply where the ask-family namespace gate above actually honors
        # them today — Discord namespaces every ask-family command; Telegram
        # and web do not, so advertising these there would be misleading.
        is_native_ask_channel = channel.startswith("discord")
        guests = guest_personas(_personas_dir()) if is_native_ask_channel else {}
        guest_lines = "".join(
            f"`/ask-{p.name} <question>` — Ask {p.display_name} {p.emoji} (novelty persona, own session)\n"
            for p in guests.values()
        )
        ask_reset_line = (
            "`/ask... reset` — Reset that ask session (separate from main session)\n"
            if is_native_ask_channel else ""
        )
        await send_fn(
            "**Helix Commands**\n"
            "`/new` or `/reset` — Start a new session\n"
            "`/model [alias]` — Switch model (haiku/sonnet/opus)\n"
            "`/compact` — Summarize and compress current session history\n"
            "`/status` — Show session + model info\n"
            "`/memory` — Open today's memory log\n"
            "`/clear` — Clear session history\n"
            "`/think [deep]` — Deep reasoning mode\n"
            "`/ask <question>` — Ask a question, get an immediate reply (own session)\n"
            + guest_lines +
            ask_reset_line +
            "`/do <task>` — Execute a task\n"
            "`/remember <text>` — Save to memory\n"
            "`/forget <text>` — Remove from memory\n"
            "`/session` — Show session details\n"
            "`/heartbeat` — Trigger a heartbeat check\n"
            "`/queue <prompt>` — Add a task to the background queue\n"
            "`/tasks` — Show task queue status\n"
            "`/tasks clear` — Remove completed/errored tasks\n"
            "`/tasks cancel <id>` — Cancel a pending task\n"
            "`/jobs [dismiss|interested|applied <id>]` — View/manage job monitor matches\n"
            "`/skills` — List installed skills\n"
            "`/skill <name>` — View a skill preview\n"
            "`/skill new <name>` — Scaffold a new skill in the workspace\n"
        )
        return True

    # ── /new | /reset | /clear ─────────────────────────────────────────────
    if cmd in ("/new", "/reset", "/clear"):
        await session_manager.reset_session(channel, peer)
        await send_fn("Session reset. Fresh start.")
        return True

    # ── /model ─────────────────────────────────────────────────────────────
    if cmd == "/model":
        if not args:
            session = await session_manager.get_or_create(channel, peer)
            roster = cfg.models.roster
            lines = [f"Current model: `{session['model']}`", "", "Available:"]
            for m in roster:
                lines.append(f"  `{m.alias}` ({m.tier}) — {m.description}")
            await send_fn("\n".join(lines))
        else:
            try:
                model_id = cfg.models.resolve(args.strip())
                session = await session_manager.get_or_create(channel, peer)
                await session_manager.set_model(session["session_id"], model_id)
                await send_fn(f"Model switched to `{args.strip()}` ({model_id})")
            except ValueError:
                await send_fn(f"Unknown model: `{args}`. Try: haiku, sonnet, opus")
        return True

    # ── /compact ───────────────────────────────────────────────────────────
    if cmd == "/compact":
        session = await session_manager.get_or_create(channel, peer)
        sid = session["session_id"]
        messages = await session_manager.async_read_transcript(sid)

        if len(messages) < 4:
            await send_fn("Nothing to compact — session is too short.")
            return True

        await send_fn(f"Compacting {len(messages)} messages... hang tight.")

        # Format transcript for summarization
        transcript_text = "\n".join(
            f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
            for m in messages
        )

        summary_prompt = (
            "Summarize the following conversation into a concise but thorough context block. "
            "Preserve all important details: decisions made, code written or discussed, "
            "tasks completed, current state of any work in progress, and what was being "
            "worked on. Write it as a briefing for someone picking up this work from where "
            "it left off. Be specific — include file names, variable names, commands, "
            "or anything actionable that was discussed.\n\n"
            f"CONVERSATION:\n{transcript_text}"
        )

        from core.cli_backend import call_claude

        compact_model = cfg.models.compaction_id

        try:
            summary, _, _usage = await call_claude(
                model=compact_model,
                system="You are an expert at summarizing technical conversations clearly and concisely.",
                user_message=summary_prompt,
                is_new_session=True,
            )
        except Exception as e:
            await send_fn(f"Compact failed: {e}")
            return True

        # Persist summary, clear session, mark compacted
        await session_manager.compact_session(sid, summary)

        # Overwrite local transcript with just the summary
        session_manager.overwrite_transcript(sid, [
            {"role": "assistant", "content": f"[Compacted session summary]\n{summary}"}
        ])

        await send_fn(
            f"✅ Compacted — {len(messages)} messages summarized.\n"
            "Your next message will continue with the full context preserved."
        )
        return True

    # ── /status ────────────────────────────────────────────────────────────
    if cmd == "/status":
        session = await session_manager.get_or_create(channel, peer)
        from datetime import datetime
        import zoneinfo
        tz = zoneinfo.ZoneInfo(cfg.timezone)
        last = datetime.fromtimestamp(session["last_active"], tz).strftime(f"%Y-%m-%d %H:%M {cfg.timezone}")
        tokens_used = session.get("token_count", 0)
        ctx_window = session.get("context_window", 0)

        if ctx_window:
            pct = (tokens_used / ctx_window * 100)
            ctx_line = f"Context: `{tokens_used:,} / {ctx_window:,}` ({pct:.1f}%)"
        else:
            ctx_line = f"Tokens (est): `{tokens_used:,}`"

        lines = [
            "**Helix Status**",
            f"Agent: `{session['agent_id']}`",
            f"Session ID: `{session['session_id'][:8]}...`",
            f"Model: `{session['model']}`",
            f"Last active: {last}",
            f"Compactions: `{session['compacted']}`",
            ctx_line,
        ]
        lines.append(f"Channel: {channel} | Peer: {peer}")

        await send_fn("\n".join(lines))
        return True

    # ── /session ───────────────────────────────────────────────────────────
    if cmd == "/session":
        sessions = await session_manager.list_sessions()
        if not sessions:
            await send_fn("No active sessions.")
        else:
            lines = [f"**Active Sessions** ({len(sessions)})"]
            for s in sessions[:10]:
                lines.append(f"  `{s['session_id'][:8]}` {s['channel']}:{s['peer']} [{s['model']}]")
            await send_fn("\n".join(lines))
        return True

    # ── /memory ────────────────────────────────────────────────────────────
    if cmd == "/memory":
        from datetime import datetime
        import zoneinfo
        tz = zoneinfo.ZoneInfo(cfg.timezone)
        today = datetime.now(tz).strftime("%Y-%m-%d")
        memory_file = Path(cfg.workspace_path) / "memory" / f"{today}.md"
        if memory_file.exists():
            content = memory_file.read_text()
            # Send first 1500 chars
            preview = content[:1500]
            if len(content) > 1500:
                preview += f"\n\n[...{len(content) - 1500} more chars in {memory_file}]"
            await send_fn(f"**Memory log ({today}):**\n{preview}")
        else:
            await send_fn(f"No memory log for today ({today}).")
        return True

    # ── /heartbeat ─────────────────────────────────────────────────────────
    if cmd == "/heartbeat":
        await send_fn("Running heartbeat check...")
        result = await agent_loop.run_heartbeat(channel, peer)
        if result:
            await send_fn(result)
        else:
            await send_fn("HEARTBEAT_OK — nothing needs attention.")
        return True

    # ── /skills | /skill ──────────────────────────────────────────────────
    if cmd in ("/skills", "/skill"):
        # Skills are private workspace instructions, just like the job profile.
        # can_manage_session is also true for non-owner private chats.
        if not allow_bash:
            await send_fn("⛔ The /skill and /skills commands are owner-only.")
            return True
        skill_args = args.strip()
        if skill_args.lower() == "new":
            await send_fn("Usage: `/skill new <name>`")
            return True
        if cmd == "/skills" and not skill_args:
            try:
                skills = list_skills(cfg.workspace_path)
            except ValueError as e:
                await send_fn(str(e))
                return True
            if not skills:
                await send_fn(
                    "No skills installed yet.\n"
                    "Use `/skill new <name>` or create `skills/<name>/SKILL.md` in the workspace."
                )
                return True
            lines = [f"**Skills** ({len(skills)})"]
            for skill in skills[:20]:
                desc = f" — {skill['description']}" if skill["description"] else ""
                lines.append(f"`{skill['id']}`{desc}")
            await send_fn("\n".join(lines))
            return True

        if skill_args.lower().startswith("new "):
            skill_name = skill_args[4:].strip()
            if not skill_name:
                await send_fn("Usage: `/skill new <name>`")
                return True
            try:
                created = create_skill(cfg.workspace_path, skill_name)
            except FileExistsError:
                await send_fn(f"Skill `{skill_name}` already exists.")
                return True
            except ValueError as e:
                await send_fn(str(e))
                return True
            await send_fn(
                f"✅ Skill created: `{created['id']}`\n"
                f"Path: `{created['path']}`\n"
                "You can edit it in the Skills tab or tell your agent to refine it."
            )
            return True

        if not skill_args:
            await send_fn("Usage: `/skills`, `/skill <name>`, or `/skill new <name>`")
            return True
        try:
            skill = read_skill(cfg.workspace_path, skill_args)
        except FileNotFoundError:
            await send_fn(f"Skill `{skill_args}` not found.")
            return True
        except ValueError as e:
            await send_fn(str(e))
            return True
        preview = skill["content"][:1500]
        if len(skill["content"]) > 1500:
            preview += f"\n\n[...{len(skill['content']) - 1500} more chars in {skill['path']}]"
        await send_fn(f"**{skill['name']}**\n`{skill['path']}`\n\n{preview}")
        return True

    # ── /queue ─────────────────────────────────────────────────────────────
    if cmd == "/queue":
        if not _queue_manager:
            await send_fn("Task queue not available.")
            return True
        if not args.strip():
            await send_fn("Usage: `/queue <prompt>` — adds a background task.\nExample: `/queue summarize all my notes from this week`")
            return True
        task = await _queue_manager.add_task(args.strip(), channel, peer, allow_bash=allow_bash)
        if task is None:
            await send_fn("⚠️ Queue is full (max 50 pending tasks). Use `/tasks clear` to free up space.")
        else:
            depth = await _queue_manager.queue_depth()
            pending = depth.get("pending", 0)
            position = pending  # this task is now the last pending
            await send_fn(
                f"✅ Task queued — ID `{task['id']}`\n"
                f"**Prompt:** {args.strip()[:120]}{'…' if len(args.strip()) > 120 else ''}\n"
                f"Position in queue: {position}"
            )
        return True

    # ── /tasks ─────────────────────────────────────────────────────────────
    if cmd == "/tasks":
        if not _queue_manager:
            await send_fn("Task queue not available.")
            return True

        sub = args.strip().lower() if args else ""

        if sub == "clear":
            n = await _queue_manager.clear_done()
            await send_fn(f"🗑️ Cleared {n} completed/errored task(s).")
            return True

        if sub.startswith("cancel"):
            cancel_parts = sub.split(None, 1)
            if len(cancel_parts) < 2:
                await send_fn("Usage: `/tasks cancel <id>`")
                return True
            task_id = cancel_parts[1].strip()
            ok = await _queue_manager.cancel_task(task_id)
            if ok:
                await send_fn(f"✅ Task `{task_id}` cancelled.")
            else:
                await send_fn(f"Task `{task_id}` not found or already running/done.")
            return True

        # Default: show queue status
        tasks = await _queue_manager.list_tasks(limit=15)
        depth = await _queue_manager.queue_depth()
        if not tasks:
            await send_fn("Task queue is empty. Use `/queue <prompt>` to add tasks.")
            return True

        # Summary line
        parts = []
        for s, label in [("pending", "⏳ pending"), ("running", "⚙️ running"),
                         ("done", "✅ done"), ("error", "❌ error")]:
            if depth.get(s, 0):
                parts.append(f"{depth[s]} {label}")
        header = " · ".join(parts) if parts else "empty"

        lines = [f"**Task Queue** — {header}\n"]
        from datetime import datetime as _dt
        for t in tasks:
            icon = {"pending": "⏳", "running": "⚙️", "done": "✅", "error": "❌"}.get(t["status"], "?")
            prompt_preview = t["prompt"][:60].rstrip()
            if len(t["prompt"]) > 60:
                prompt_preview += "…"
            age = ""
            if t.get("completed_at"):
                secs = int(_dt.utcnow().timestamp() - t["completed_at"])
                if secs < 3600:
                    age = f" · {secs // 60}m ago"
                else:
                    age = f" · {secs // 3600}h ago"
            lines.append(f"{icon} `{t['id']}` {prompt_preview}{age}")
            if t["status"] == "done" and t.get("summary"):
                # Show first line of summary
                first_line = t["summary"].split("\n")[0][:100]
                lines.append(f"   ↳ {first_line}")
            elif t["status"] == "error" and t.get("error"):
                lines.append(f"   ↳ ❌ {t['error'][:80]}")

        lines.append("\nUse `/tasks clear` to remove finished tasks.")
        await send_fn("\n".join(lines))
        return True

    # ── /jobs ──────────────────────────────────────────────────────────────
    if cmd == "/jobs":
        # allow_bash is the adapter's is_owner_sender() bit — jobs data is
        # personal, so gate on owner, not can_manage_session (true for any
        # authorized user in a 1:1 DM).
        if not allow_bash:
            await send_fn("⛔ The /jobs command is owner-only.")
            return True
        if not _job_store:
            await send_fn("job monitor is not enabled")
            return True

        _JOB_ACTIONS = {"dismiss": "dismissed", "interested": "interested", "applied": "applied"}

        def _short_title(job: dict) -> str:
            title = job.get("title") or "Untitled"
            return title if len(title) <= 80 else title[:79] + "…"

        parts = args.split(None, 1)
        sub = parts[0].lower() if parts else ""
        if sub in _JOB_ACTIONS:
            if len(parts) < 2:
                await send_fn(f"Usage: `/jobs {sub} <id>`")
                return True
            try:
                job_id = int(parts[1])
            except ValueError:
                await send_fn("Invalid job ID.")
                return True

            job = await _job_store.get_job(job_id)
            if not job:
                await send_fn(f"job #{job_id} not found")
                return True
            state = _JOB_ACTIONS[sub]
            await _job_store.set_user_state(job_id, state)
            await send_fn(f"✅ Job #{job_id} ({_short_title(job)}) marked as {state}.")
            return True
        if sub:
            await send_fn("Usage: `/jobs` or `/jobs dismiss|interested|applied <id>`")
            return True

        # summary
        run = await _job_store.get_last_run()
        if not run:
            await send_fn("No job monitor runs recorded.")
            return True

        status = run.get("status", "unknown")
        fin = run.get("finished_at")
        import datetime, zoneinfo
        tz = zoneinfo.ZoneInfo(cfg.timezone)
        if fin:
            dt = datetime.datetime.fromisoformat(fin).astimezone(tz)
            fin_str = dt.strftime(f"%Y-%m-%d %H:%M {cfg.timezone}")
        else:
            fin_str = "running"

        summ = {}
        try:
            import json
            summ = json.loads(run.get("summary_json", "{}"))
        except (ValueError, TypeError):
            pass

        f = summ.get("fetched", 0)
        n = summ.get("new_jobs", 0)
        s = summ.get("scored", 0)
        m = summ.get("matched_jobs", 0)
        source = run.get("source", "unknown")

        unscored = await _job_store.unscored_jobs(100)
        u_count = len(unscored)
        if u_count == 100: u_count = "100+"

        lines = [
            "**Job Monitor**",
            f"Last run: `{status}` ({fin_str}) — source: `{source}`",
            f"Run stats: `{f}` fetched, `{n}` new, `{s}` scored, `{m}` matched",
            f"Unscored queue: `{u_count}`",
            "",
            "**Recent Top Matches**"
        ]

        jobs_new = await _job_store.list_jobs(include_closed=False, user_state="new", min_score=cfg.jobs.score_threshold, limit=5)
        jobs_int = await _job_store.list_jobs(include_closed=False, user_state="interested", min_score=cfg.jobs.score_threshold, limit=5)
        top_matches = sorted(jobs_new + jobs_int, key=lambda x: x["first_seen_at"], reverse=True)[:5]

        if not top_matches:
            lines.append("No recent high-scoring matches.")
        else:
            companies = await _job_store.list_companies()
            c_map = {c["id"]: c["name"] for c in companies}
            for j in top_matches:
                cname = c_map.get(j["company_id"], "Unknown")
                lines.append(f"`#{j['id']}` {_short_title(j)} @ {cname} — score `{j['score']}` [{j['user_state']}]")

        await send_fn("\n".join(lines))
        return True

    # ── /agent ─────────────────────────────────────────────────────────────
    if cmd == "/agent":
        import re as _re
        identity_file = Path(cfg.workspace_path) / "IDENTITY.md"
        if not identity_file.exists():
            await send_fn("No IDENTITY.md found in workspace.")
            return True
        content = identity_file.read_text()
        fields = dict(_re.findall(r"\*\*([^*]+):\*\*\s*(.+)", content))

        def _field(*names: str, default: str = "_(not set)_") -> str:
            for n in names:
                for k, v in fields.items():
                    if k.strip().lower() == n.lower():
                        v = v.strip()
                        return v if v else default
            return default

        name = _field("Name")
        full_name = _field("Full name", default="")
        emoji = _field("Emoji", default="")
        vibe = _field("Vibe")
        lines = [f"**Agent Identity** {emoji}".strip()]
        lines.append(f"Name: `{name}`" + (f" (full name: `{full_name}`)" if full_name else ""))
        lines.append(f"Vibe: {vibe}")
        await send_fn("\n".join(lines))
        return True

    # ── /stop ──────────────────────────────────────────────────────────────
    if cmd == "/stop":
        # Sending this command already cancels any in-flight request for this
        # sender via the debounce-collision logic in the channel adapter
        # (a new incoming message replaces/cancels the task tracked for that
        # sender). This handler just confirms it for the user.
        await send_fn("🛑 Stopped. Any in-flight request for this session has been cancelled.")
        return True

    # ── Check custom commands ──────────────────────────────────────────────
    commands_dir = Path(cfg.workspace_path) / "commands"
    if commands_dir.exists():
        # cmd is like "/mycmd" -> look for "mycmd.md"
        # Strip the leading slash and reject names containing path separators to
        # prevent directory traversal (e.g. "/../../../etc/passwd").
        cmd_name = cmd.lstrip("/")
        if "/" in cmd_name or "\\" in cmd_name or ".." in cmd_name:
            await send_fn(f"Unknown command: `{cmd}`. Try `/help`")
            return True
        cmd_file = commands_dir / f"{cmd_name}.md"
        # Canonicalize both paths and verify the command file is inside commands_dir
        try:
            resolved = cmd_file.resolve()
            resolved_dir = commands_dir.resolve()
            if not str(resolved).startswith(str(resolved_dir) + "/") and resolved != resolved_dir:
                await send_fn(f"Unknown command: `{cmd}`. Try `/help`")
                return True
        except Exception:
            await send_fn(f"Unknown command: `{cmd}`. Try `/help`")
            return True
        if cmd_file.exists():
            cmd_content = cmd_file.read_text()
            injected = f"[Custom command /{cmd_name} triggered]\n\n{cmd_content}\n\nUser args: {args}"
            # Run through agent loop
            response_parts = []
            async for chunk in agent_loop.run(channel, peer, injected, allow_bash=allow_bash):
                response_parts.append(chunk)
            full = "".join(response_parts)
            if full.strip() and full.strip() != "NO_REPLY":
                await send_fn(full)
            return True

    # ── Agent-handled commands: wrap and pass through ──────────────────────
    # A discovered-but-non-namespaced ask command (Telegram/web) falls through
    # to the unknown-command reply below rather than being routed as agent text.
    if cmd in AGENT_COMMANDS or ask_in_namespace:
        return False  # Let caller route with modified message

    # Unknown slash command
    await send_fn(f"Unknown command: `{cmd}`. Try `/help`")
    return True


def wrap_agent_slash(command_str: str) -> str:
    """Wrap agent-handled slash commands with special framing."""
    parts = command_str.split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    if cmd == "/think":
        level = args or "normal"
        return f"[Deep thinking mode: {level}] Please think carefully and thoroughly about the following, then provide your response."
    elif cmd == "/do":
        return f"[Task request] Please complete the following task:\n\n{args}"
    elif cmd == "/remember":
        return f"[Memory request] Please save the following to your memory:\n\n{args}"
    elif cmd == "/forget":
        return f"[Memory request] Please remove the following from your memory if you have it:\n\n{args}"
    elif cmd == "/ask" or cmd.startswith("/ask-"):
        return args
    return command_str

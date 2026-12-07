"""
Helix Agent Loop
Routes agent calls through Claude Code's CLI with configured local-first routing.
Session continuity: each (channel, peer) pair maps to a persistent Claude Code
session resumed with --resume. New day = new session (daily reset).
NO_REPLY sentinel suppresses responses (heartbeat use).
"""

import asyncio
import logging
import weakref
from typing import AsyncGenerator, Optional

from core.config import get_config
from core.session_manager import SessionManager
from core.context_engine import build_system_prompt
from core.cli_backend import call_claude

logger = logging.getLogger("helix.agent")

NO_REPLY = "NO_REPLY"
# Yielded by run() when a turn fails. channels/discord_adapter.AGENT_ERROR_REPLY
# and the Telegram adapter use the same text, so keep them in sync.
AGENT_ERROR_TEXT = "Something went wrong. Please try again."


class AgentTurnError(RuntimeError):
    """The agent turn failed (as opposed to returning an empty or NO_REPLY reply)."""


class AgentLoop:
    def __init__(self, session_manager: SessionManager):
        self.session_manager = session_manager
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def _get_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def run(
        self,
        channel: str,
        peer: str,
        user_message: str,
        model_override: Optional[str] = None,
        allow_bash: bool = True,
        persona: Optional[str] = None,
        heartbeat: bool = False,
    ) -> AsyncGenerator[str, None]:
        """
        Main agent turn. Yields response text.
        Yields NO_REPLY sentinel if response should be suppressed.
        allow_bash=False omits the Bash tool — used for non-owner senders.
        """
        async with self._get_lock(f"{channel}:{peer}"):
            session = await self.session_manager.get_or_create(channel, peer)
            session_id = session["session_id"]
            model_id = model_override or session["model"]
            claude_session_id = session.get("claude_session_id")
            is_new_session = claude_session_id is None
            try:
                system = build_system_prompt(is_new_session=is_new_session, persona=persona)

                # Deliver pending context (model-switch carry-over, compaction
                # summary, job-monitor notes). Model switch and compaction clear
                # claude_session_id, so their context always lands on a new
                # session; job notes can arrive mid-session, so pop every turn.
                pending = await self.session_manager.pop_pending_context(session_id)
                if pending:
                    user_message = f"{pending}\n\n{user_message}"

                try:
                    response_text, used_session_id, usage = await call_claude(
                        model=model_id,
                        system=system,
                        user_message=user_message,
                        claude_session_id=claude_session_id,
                        is_new_session=is_new_session,
                        allow_bash=allow_bash,
                        heartbeat=heartbeat,
                    )
                except BaseException:
                    # The model never saw the pending context; put it back so
                    # the next turn delivers it (also on cancellation).
                    if pending:
                        try:
                            await self.session_manager.restore_pending_context(session_id, pending)
                        except Exception:
                            logger.exception("Failed to restore pending context [%s:%s]", channel, peer)
                    raise

                # Persist claude_session_id if new or changed (fresh start or resume fallback)
                if used_session_id and used_session_id != claude_session_id:
                    await self.session_manager.set_claude_session_id(session_id, used_session_id)

                # NO_REPLY check — match prefix so "NO_REPLY\n\n(explanation)" is also suppressed
                if response_text.strip().startswith(NO_REPLY):
                    yield NO_REPLY
                    return

                # Audit log
                await self.session_manager.append_message(session_id, "user", user_message)
                await self.session_manager.append_message(session_id, "assistant", response_text)
                await self.session_manager.update_activity(session_id, usage)

                yield response_text

            except Exception:
                logger.exception("Agent loop error [%s:%s]", channel, peer)
                yield AGENT_ERROR_TEXT

    async def _collect(self, channel: str, peer: str, message: str, model: str = None,
                       allow_bash: bool = True, heartbeat: bool = False,
                       raise_on_error: bool = False) -> Optional[str]:
        """Run agent and collect full response. Returns None for empty/NO_REPLY.

        A failed turn also returns None unless raise_on_error=True, in which
        case it raises AgentTurnError so callers can tell failure from silence.
        """
        try:
            parts = []
            async for chunk in self.run(channel, peer, message, model_override=model, allow_bash=allow_bash, heartbeat=heartbeat):
                parts.append(chunk)
        except Exception as e:
            logger.warning(f"Agent error [{channel}:{peer}]: {e}")
            if raise_on_error:
                raise AgentTurnError(str(e) or type(e).__name__) from e
            return None
        full = "".join(parts)
        if full.strip() == AGENT_ERROR_TEXT:
            if raise_on_error:
                raise AgentTurnError("Agent turn failed (see logs)")
            return None
        if not full.strip() or full.strip().startswith(NO_REPLY):
            return None
        return full

    async def run_heartbeat(self, channel: str, peer: str) -> Optional[str]:
        """Silent heartbeat turn. Returns response or None if NO_REPLY."""
        import zoneinfo
        from datetime import datetime as _dt
        cfg = get_config()

        tz = zoneinfo.ZoneInfo(cfg.timezone)
        hour = _dt.now(tz).hour
        if 8 <= hour < 23:
            heartbeat_prompt = (
                "Heartbeat check (daytime). "
                "ONLY reply if there is something genuinely urgent requiring immediate attention. "
                "If nothing is urgent, reply exactly: NO_REPLY"
            )
        else:
            heartbeat_prompt = (
                "Nightly heartbeat. HEARTBEAT.md is already in your context — follow it strictly. "
                "Only run each nightly task once (check heartbeat-state.json). "
                "If all tasks are already done for today, reply exactly: NO_REPLY"
            )
        return await self._collect(channel, "heartbeat", heartbeat_prompt, cfg.models.heartbeat_id, heartbeat=True)

    async def run_cron(
        self,
        cron_id: str,
        name: str,
        prompt: str,
        model: Optional[str] = None,
    ) -> Optional[str]:
        """Run a user-defined cron job. Returns response or None if NO_REPLY."""
        cfg = get_config()
        model_id = cfg.models.resolve(model) if model else cfg.models.heartbeat_id
        return await self._collect("cron", cron_id, prompt, model_id)

"""Regressions for the core review fixes: pending context, failure status,
process-group kill, stale queue rows and local MCP search errors."""

import asyncio
import json
import signal
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from core import cli_backend as backend
from core.config import HelixConfig


# ─── helpers ────────────────────────────────────────────────────────────────

@pytest.fixture
def sm_factory(tmp_path, monkeypatch):
    import core.session_manager as sm_mod

    def _db(agent_id):
        p = tmp_path / agent_id
        p.mkdir(parents=True, exist_ok=True)
        return p / "sessions.db"

    def _tp(agent_id, session_id):
        p = tmp_path / agent_id
        p.mkdir(parents=True, exist_ok=True)
        return p / f"{session_id}.jsonl"

    monkeypatch.setattr(sm_mod, "_db_path", _db)
    monkeypatch.setattr(sm_mod, "_transcript_path", _tp)
    monkeypatch.setattr(sm_mod, "get_config",
                        lambda: HelixConfig(workspace_path=str(tmp_path)))
    return lambda: sm_mod.SessionManager(agent_id="test-agent")


@pytest.fixture
def queue_db(tmp_path, monkeypatch):
    import core.queue_manager as qm_mod
    path = tmp_path / "queue.db"
    monkeypatch.setattr(qm_mod, "QUEUE_DB_PATH", path)
    monkeypatch.setattr(qm_mod, "get_config",
                        lambda: HelixConfig(workspace_path=str(tmp_path)))
    return path


def _loop_with(sm, call_claude):
    from core.agent_loop import AgentLoop
    loop_ = AgentLoop(sm)
    return loop_, (
        patch("core.agent_loop.build_system_prompt", lambda **kw: "SYSTEM"),
        patch("core.agent_loop.call_claude", call_claude),
    )


# ─── 1. pending context ────────────────────────────────────────────────────

@pytest.mark.anyio
async def test_daily_reset_keeps_pending_context(sm_factory):
    sm = sm_factory()
    await sm.start()
    try:
        old = await sm.get_or_create("discord_dm", "42")
        await sm.append_pending_context(old["session_id"], "[jobs] 3 new matches")
        await sm._db.execute("UPDATE sessions SET last_active=0 WHERE session_id=?",
                             (old["session_id"],))
        await sm._db.commit()
        new = await sm.get_or_create("discord_dm", "42")
        assert new["session_id"] != old["session_id"]
        assert await sm.pop_pending_context(new["session_id"]) == "[jobs] 3 new matches"
    finally:
        await sm.stop()


@pytest.mark.anyio
async def test_pending_context_delivered_on_resumed_turn(sm_factory):
    sm = sm_factory()
    await sm.start()
    try:
        session = await sm.get_or_create("discord_dm", "42")
        await sm.set_claude_session_id(session["session_id"], "claude-1")
        await sm.append_pending_context(session["session_id"], "[jobs] note")
        seen = {}

        async def fake_call(**kw):
            seen.update(kw)
            return "ok", "claude-1", {}

        loop_, patches = _loop_with(sm, fake_call)
        with patches[0], patches[1]:
            out = [c async for c in loop_.run("discord_dm", "42", "hello")]
        assert out == ["ok"]
        assert seen["is_new_session"] is False
        assert seen["user_message"] == "[jobs] note\n\nhello"
        assert await sm.pop_pending_context(session["session_id"]) is None
    finally:
        await sm.stop()


# ─── 3. pending context restored on failure ────────────────────────────────

@pytest.mark.anyio
async def test_pending_context_restored_when_call_fails(sm_factory):
    sm = sm_factory()
    await sm.start()
    try:
        session = await sm.get_or_create("discord_dm", "42")
        sid = session["session_id"]
        await sm.append_pending_context(sid, "[jobs] first")

        async def failing_call(**kw):
            # A note that lands mid-turn must stay after the restored one.
            await sm.append_pending_context(sid, "[jobs] second")
            raise RuntimeError("boom")

        from core.agent_loop import AGENT_ERROR_TEXT
        loop_, patches = _loop_with(sm, failing_call)
        with patches[0], patches[1]:
            out = [c async for c in loop_.run("discord_dm", "42", "hello")]
        assert out == [AGENT_ERROR_TEXT]
        assert await sm.pop_pending_context(sid) == "[jobs] first\n\n[jobs] second"
    finally:
        await sm.stop()


# ─── 2. failures vs empty replies ──────────────────────────────────────────

def test_error_text_matches_discord_adapter():
    from channels.discord_adapter import AGENT_ERROR_REPLY
    from core.agent_loop import AGENT_ERROR_TEXT
    assert AGENT_ERROR_TEXT == AGENT_ERROR_REPLY


def _fake_run(*chunks):
    async def run(*args, **kwargs):
        for c in chunks:
            yield c
    return run


@pytest.mark.anyio
async def test_collect_distinguishes_failure_from_silence():
    from core.agent_loop import AGENT_ERROR_TEXT, AgentLoop, AgentTurnError
    loop_ = AgentLoop(MagicMock())

    loop_.run = _fake_run(AGENT_ERROR_TEXT)
    assert await loop_._collect("c", "p", "m") is None
    with pytest.raises(AgentTurnError):
        await loop_._collect("c", "p", "m", raise_on_error=True)

    loop_.run = _fake_run("NO_REPLY")
    assert await loop_._collect("c", "p", "m", raise_on_error=True) is None

    quoted = f"The log said: {AGENT_ERROR_TEXT} It was a 404."
    loop_.run = _fake_run(quoted)
    assert await loop_._collect("c", "p", "m") == quoted


async def _stop_processor(qm):
    # Drive _run_next() by hand; the background loop must not race for the row.
    qm._processor_task.cancel()
    try:
        await qm._processor_task
    except asyncio.CancelledError:
        pass
    qm._processor_task = None


@pytest.mark.anyio
async def test_failed_queue_task_records_error(queue_db):
    from core.agent_loop import AGENT_ERROR_TEXT, AgentLoop
    from core.queue_manager import QueueManager

    agent = AgentLoop(MagicMock())
    agent.run = _fake_run(AGENT_ERROR_TEXT)
    notify = SimpleNamespace(notify=AsyncMock())
    qm = QueueManager()
    qm.set_agent_loop(agent)
    qm.set_notification_service(notify)
    await qm.start()
    await _stop_processor(qm)
    try:
        task = await qm.add_task("do it", "discord", "1")
        await qm._run_next()
        row = await qm.get_task(task["id"])
    finally:
        await qm.stop()
    assert row["status"] == "error"
    assert row["error"]
    assert notify.notify.await_args.args[0].startswith("❌")


@pytest.mark.anyio
async def test_silent_queue_task_is_still_done(queue_db):
    from core.agent_loop import AgentLoop
    from core.queue_manager import QueueManager

    agent = AgentLoop(MagicMock())
    agent.run = _fake_run("NO_REPLY")
    qm = QueueManager()
    qm.set_agent_loop(agent)
    await qm.start()
    await _stop_processor(qm)
    try:
        task = await qm.add_task("do it", "discord", "1")
        await qm._run_next()
        row = await qm.get_task(task["id"])
    finally:
        await qm.stop()
    assert row["status"] == "done"
    assert row["result"] == "(no response)"


# ─── 5. stale running rows ─────────────────────────────────────────────────

@pytest.mark.anyio
async def test_start_marks_stale_running_tasks_interrupted(queue_db):
    from core.queue_manager import QueueManager

    qm = QueueManager()
    await qm.start()
    task = await qm.add_task("long job", "discord", "1")
    await qm._db.execute("UPDATE task_queue SET status='running' WHERE id=?", (task["id"],))
    await qm._db.commit()
    await qm.stop()

    qm = QueueManager()
    await qm.start()
    try:
        row = await qm.get_task(task["id"])
    finally:
        await qm.stop()
    assert row["status"] == "error"
    assert row["error"] == "interrupted"
    assert row["completed_at"] is not None


@pytest.mark.anyio
async def test_queue_timestamps_are_epoch_seconds(queue_db):
    from core.queue_manager import QueueManager

    qm = QueueManager()
    await qm.start()
    try:
        task = await qm.add_task("x", "discord", "1")
    finally:
        await qm.stop()
    assert abs(task["created_at"] - time.time()) < 5


# ─── 4. process-group kill ─────────────────────────────────────────────────

@pytest.mark.anyio
async def test_timeout_kills_process_group(monkeypatch):
    proc = SimpleNamespace(pid=4242, returncode=None, kill=Mock(), wait=AsyncMock())

    async def stall(**kwargs):
        await asyncio.Event().wait()
    proc.communicate = stall
    spawn = AsyncMock(return_value=proc)
    killpg = Mock()
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(backend.os, "killpg", killpg)

    with pytest.raises(TimeoutError):
        await backend._invoke_once("m", "s", "msg", ["--session-id", "x"], 0.01, True, {})
    assert spawn.await_args.kwargs["start_new_session"] is True
    killpg.assert_called_once_with(4242, signal.SIGKILL)
    proc.wait.assert_awaited_once()


@pytest.mark.anyio
async def test_already_gone_group_still_reaped(monkeypatch):
    proc = SimpleNamespace(pid=4242, kill=Mock(), wait=AsyncMock())

    async def stall(**kwargs):
        await asyncio.Event().wait()
    proc.communicate = stall
    monkeypatch.setattr(backend.os, "killpg", Mock(side_effect=ProcessLookupError))
    with pytest.raises(TimeoutError):
        await backend._communicate(proc, "", 0.01)
    proc.wait.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
async def test_timeout_does_not_hang_on_grandchild_holding_pipe(monkeypatch):
    # The grandchild inherits stdout; killing only `sh` leaves the pipe open
    # and proc.wait() blocks until the grandchild exits.
    monkeypatch.setattr(backend, "HELIX_DIR", backend.Path("/"))
    proc = await backend._spawn(["/bin/sh", "-c", "sleep 30 & sleep 30"], {"PATH": "/bin:/usr/bin"})
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(backend._communicate(proc, "", 0.3), timeout=10)
    assert time.monotonic() - started < 5


# ─── 6. local MCP search errors ────────────────────────────────────────────

OUTAGE = "Error executing tool search: Web search backend unavailable: ratelimit"


def _search_call(call_id, tool, is_error, content):
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": tool, "id": call_id}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": call_id, "is_error": is_error,
             "content": content}]}},
    ]


def mcp_search_events(*, is_error=True, tool=backend.LOCAL_SEARCH_TOOL, content=None):
    return _search_call("toolu_1", tool, is_error,
                        content if content is not None else (OUTAGE if is_error else "{}")) + [
        {"type": "result", "is_error": False, "result": "Search finished",
         "session_id": "session", "modelUsage": {}},
    ]


def test_mcp_search_non_outage_errors_stay_local():
    validation = "Error executing tool search: max_results: Input should be <= 10"
    assert not backend._has_search_backend_error(mcp_search_events(content=validation))
    recovered = (_search_call("toolu_1", backend.LOCAL_SEARCH_TOOL, True, OUTAGE)
                 + _search_call("toolu_2", backend.LOCAL_SEARCH_TOOL, False, "{}"))
    assert not backend._has_search_backend_error(recovered)
    # Text-block content (list form) is matched too.
    listed = [{"type": "text", "text": OUTAGE}]
    assert backend._has_search_backend_error(mcp_search_events(content=listed))


def test_web_tools_no_results_is_empty_and_outage_is_marked(monkeypatch):
    from ddgs.exceptions import DDGSException
    from core import web_tools
    assert web_tools.SEARCH_UNAVAILABLE == backend.SEARCH_UNAVAILABLE

    class Fake:
        def __init__(self, exc):
            self.exc = exc
        def __call__(self, timeout):
            return self
        def text(self, query, max_results):
            raise self.exc

    monkeypatch.setattr(web_tools, "DDGS", Fake(DDGSException("No results found.")))
    assert web_tools.search("obscure", 3)["sources"] == []

    class Flaky(Fake):
        calls = 0
        def text(self, query, max_results):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise DDGSException("No results found.")
            return [{"href": "https://docs.python.org/", "title": "Docs", "body": "b"}]

    monkeypatch.setattr(web_tools, "DDGS", Flaky(None))
    assert web_tools.search("python", 3)["sources"][0]["url"] == "https://docs.python.org/"
    monkeypatch.setattr(web_tools, "DDGS", Fake(DDGSException("https://x 429 Ratelimit")))
    with pytest.raises(RuntimeError, match=backend.SEARCH_UNAVAILABLE):
        web_tools.search("query", 3)


def test_mcp_search_error_detection():
    assert backend.LOCAL_SEARCH_TOOL == "mcp__helix_web__search"
    assert backend._has_search_backend_error(mcp_search_events())
    assert not backend._has_search_backend_error(mcp_search_events(is_error=False))
    assert not backend._has_search_backend_error(mcp_search_events(tool="Read"))


@pytest.mark.anyio
async def test_mcp_search_error_resumes_on_cloud(monkeypatch):
    from core.config import ModelsConfig
    models = ModelsConfig(local_first=True, local_timeout_seconds=1)
    monkeypatch.setattr("core.config.get_config", lambda: SimpleNamespace(models=models))
    monkeypatch.setattr(backend, "_build_env", lambda: {"PATH": "/bin"})

    def proc(stdout):
        return SimpleNamespace(returncode=0, kill=Mock(), wait=AsyncMock(),
                               communicate=AsyncMock(return_value=(stdout, b"")))
    local = proc(json.dumps(mcp_search_events()).encode())
    cloud = proc(json.dumps({"result": "Verified sources", "session_id": "session",
                             "modelUsage": {}}).encode())
    spawn = AsyncMock(side_effect=[local, cloud])
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    result = await backend._invoke("claude-sonnet-4-6", "system", "research",
                                   ["--session-id", "session"], 180, allow_bash=False)
    assert result[0] == "Verified sources"
    assert spawn.await_count == 2
    assert "ANTHROPIC_BASE_URL" not in spawn.call_args_list[1].kwargs["env"]

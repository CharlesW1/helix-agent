"""Provider isolation, permissions and process cleanup for local-first agents."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import cli_backend as backend
from core.config import ModelsConfig


@pytest.fixture
def policy(monkeypatch):
    models = ModelsConfig(local_first=True, local_timeout_seconds=1)
    monkeypatch.setattr("core.config.get_config", lambda: SimpleNamespace(models=models))
    monkeypatch.setattr(backend, "_build_env", lambda: {"PATH": "/bin", "TEST_MARKER": "original"})
    return models


def process(result="local ok", *, code=0, model="qwen38-local-100k:latest"):
    body = {"result": result, "session_id": "session", "modelUsage": {
        model: {"inputTokens": 123}}}
    return SimpleNamespace(returncode=code, kill=Mock(), wait=AsyncMock(),
                           communicate=AsyncMock(return_value=(json.dumps(body).encode(), b"")))


async def request(text_only):
    if text_only:
        return await backend.call_claude_text_only("claude-haiku-4-5", "system", "message")
    return await backend._invoke("claude-sonnet-4-6", "system", "message",
                                 ["--session-id", "session"], 180, allow_bash=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("text_only", [False, True])
async def test_local_success_no_cloud(policy, monkeypatch, text_only):
    proc = process()
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    result = await request(text_only)
    assert result == "local ok" if text_only else result[0] == "local ok"
    if not text_only:
        assert result[2]["input_tokens"] == 123
    spawn.assert_awaited_once()
    cmd = spawn.call_args.args
    assert cmd[cmd.index("--model") + 1] == policy.local_model
    env = spawn.call_args.kwargs["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11434"
    assert env["CLAUDE_CODE_TOTAL_TOKENS_REMINDER"] == "off"
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "100000"
    assert env["ANTHROPIC_API_KEY"] == ""
    if text_only:
        assert cmd[cmd.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in cmd
        assert cmd[cmd.index("--setting-sources") + 1] == ""
        assert cmd[cmd.index("--allowedTools") + 1] == ""
        assert "Read" in cmd[cmd.index("--disallowedTools") + 1]
    else:
        assert cmd[cmd.index("--disallowedTools") + 1] == "Bash WebSearch"
        assert f"Read({backend.HELIX_DIR}/**)" in cmd[cmd.index("--allowedTools") + 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("text_only", [False, True])
async def test_failure_fallback_clean_env_and_same_permissions(policy, monkeypatch, text_only):
    local, cloud = process("local unavailable", code=1), process("cloud ok")
    spawn = AsyncMock(side_effect=[local, cloud])
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    result = await request(text_only)
    assert result == "cloud ok" if text_only else result[0] == "cloud ok"
    first, second = spawn.call_args_list
    cloud_model = "claude-haiku-4-5" if text_only else "claude-sonnet-4-6"
    assert second.args[second.args.index("--model") + 1] == cloud_model
    assert second.kwargs["env"] == {"PATH": "/bin", "TEST_MARKER": "original"}
    if text_only:
        for flag in ("--allowedTools", "--disallowedTools", "--system-prompt"):
            assert first.args[first.args.index(flag) + 1] == second.args[second.args.index(flag) + 1]
    else:
        for call in (first, second):
            assert "Bash" in call.args[call.args.index("--disallowedTools") + 1].split()
        assert "--mcp-config" in first.args
        assert "--mcp-config" not in second.args
        assert second.args[second.args.index("--system-prompt") + 1] == "system"
    local.communicate.assert_awaited_once_with(input=b"message")
    cloud.communicate.assert_awaited_once_with(input=b"message")


@pytest.mark.asyncio
@pytest.mark.parametrize("text_only", [False, True])
async def test_timeout_reaps_before_fallback(policy, monkeypatch, text_only):
    local, cloud = process(), process("cloud ok")
    async def stall(**kwargs):
        await asyncio.Event().wait()
    local.communicate.side_effect = stall
    async def spawn(*args, **kwargs):
        if kwargs["env"].get("ANTHROPIC_BASE_URL"):
            return local
        local.kill.assert_called_once()
        local.wait.assert_awaited_once()
        return cloud
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    await request(text_only)
    cloud.communicate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("text_only", [False, True])
async def test_cancellation_reaps_without_cloud(policy, monkeypatch, text_only):
    proc, entered = process(), asyncio.Event()
    async def stall(**kwargs):
        entered.set()
        await asyncio.Event().wait()
    proc.communicate.side_effect = stall
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(request(text_only))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
    spawn.assert_awaited_once()


async def heartbeat_request():
    return await backend._invoke("claude-sonnet-4-6", "system", "message",
                                 ["--session-id", "session"], 180, True, heartbeat=True)


@pytest.mark.asyncio
async def test_local_heartbeat_uses_read_only_limits(policy, monkeypatch):
    spawn = AsyncMock(return_value=process())
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    await heartbeat_request()
    cmd = spawn.call_args.args
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--tools") + 1] == backend.HEARTBEAT_LOCAL_TOOLS
    assert cmd[cmd.index("--add-dir") + 1] == str(backend.WORKSPACE_PATH)
    assert cmd[cmd.index("--disallowedTools") + 1] == backend.HEARTBEAT_LOCAL_DENIED
    allowed = cmd[cmd.index("--allowedTools") + 1]
    assert allowed == backend.HEARTBEAT_LOCAL_ALLOWED
    assert not allowed.startswith("Bash ") and "Bash(sqlite3 -readonly" not in allowed
    assert cmd[cmd.index("--system-prompt") + 1].endswith(backend.HEARTBEAT_LOCAL_GUIDANCE)


@pytest.mark.asyncio
async def test_heartbeat_cloud_fallback_keeps_normal_flags(policy, monkeypatch):
    spawn = AsyncMock(side_effect=[process("local unavailable", code=1), process("cloud ok")])
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    await heartbeat_request()
    cloud = spawn.call_args_list[1].args
    assert "--permission-mode" not in cloud and "--tools" not in cloud
    assert cloud[cloud.index("--system-prompt") + 1] == "system"
    assert cloud[cloud.index("--allowedTools") + 1].startswith("Bash ")


@pytest.mark.asyncio
async def test_non_heartbeat_local_request_keeps_normal_flags(policy, monkeypatch):
    spawn = AsyncMock(return_value=process())
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    await backend._invoke("claude-sonnet-4-6", "system", "message",
                          ["--session-id", "session"], 180, True)
    cmd = spawn.call_args.args
    assert "--permission-mode" not in cmd and "--tools" not in cmd
    config = json.loads(cmd[cmd.index("--mcp-config") + 1])
    assert config["mcpServers"]["helix_web"]["command"] == backend.sys.executable
    assert "mcp__helix_web__search" in cmd[cmd.index("--allowedTools") + 1]
    assert cmd[cmd.index("--disallowedTools") + 1] == "WebSearch"


@pytest.mark.asyncio
async def test_heartbeat_gets_its_own_local_timeout(policy):
    policy.local_timeout_seconds, policy.heartbeat_local_timeout_seconds = 180, 600
    attempt = AsyncMock(return_value="ok")
    await backend._route_request("claude-sonnet-4-6", 3600, attempt, True)
    assert attempt.call_args.args[1] == 600
    await backend._route_request("claude-sonnet-4-6", 3600, attempt)
    assert attempt.call_args.args[1] == 180


@pytest.mark.asyncio
async def test_permission_denials_are_logged(policy, monkeypatch, caplog):
    proc = process()
    body = json.loads(proc.communicate.return_value[0])
    body["permission_denials"] = [{"tool_name": "Bash", "tool_input": {"command": "rm x"}}]
    proc.communicate.return_value = (json.dumps(body).encode(), b"")
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with caplog.at_level("WARNING", logger="helix.cli_backend"):
        await heartbeat_request()
    assert "Permission denied: Bash" in caplog.text and "rm x" in caplog.text


@pytest.mark.asyncio
async def test_local_model_request_uses_configured_cloud_fallback(policy, monkeypatch):
    attempt = AsyncMock(side_effect=[RuntimeError("offline"), "fallback"])
    assert await backend._route_request(policy.local_model, 180, attempt) == "fallback"
    assert attempt.call_args.args[0] == "claude-sonnet-4-6"


@pytest.mark.asyncio
async def test_disabled_policy_preserves_requested_model(policy, monkeypatch):
    policy.local_first = False
    attempt = AsyncMock(return_value="legacy")
    assert await backend._route_request("claude-haiku-4-5", 180, attempt) == "legacy"
    attempt.assert_awaited_once_with("claude-haiku-4-5", 180,
                                   {"PATH": "/bin", "TEST_MARKER": "original"})


def test_local_env_does_not_change_provider_environment(policy, monkeypatch):
    original = {"CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_AUTH_TOKEN": "cloud-token"}
    monkeypatch.setattr(backend, "_build_env", lambda: dict(original))
    env = backend._local_env(policy)
    assert "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ollama"
    assert backend._build_env() == original


@pytest.mark.asyncio
async def test_invalid_scoring_output_falls_back_and_preserves_provenance(policy, monkeypatch):
    cloud = process('[{"job_id":7,"score":83,"_model_provenance":"fake"}]')
    monkeypatch.setattr(backend, "_ollama_text_only", AsyncMock(return_value="invalid scoring output"))
    spawn = AsyncMock(return_value=cloud)
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    from core.jobs.matcher import ClaudeBackend
    scores = await ClaudeBackend().score_batch("claude-sonnet-4-6", "resume", [{"id":7,"title":"Engineer"}])
    assert scores[0]["_model_provenance"] == "claude:claude-sonnet-4-6"
    spawn.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_score_provenance_is_not_taken_from_model_output(policy, monkeypatch):
    raw = backend.ScorerText('[{"job_id":7,"score":83,"_model_provenance":"fake"}]',
                              "ollama:qwen38-local-100k:latest")
    monkeypatch.setattr(backend, "_ollama_text_only", AsyncMock(return_value=raw))
    spawn = AsyncMock()
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    from core.jobs.matcher import ClaudeBackend
    scores = await ClaudeBackend().score_batch("claude-sonnet-4-6", "resume", [{"id":7,"title":"Engineer"}])
    assert scores[0]["_model_provenance"] == "ollama:qwen38-local-100k:latest"
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_scorer_sends_no_tools_or_agent_bootstrap(policy, monkeypatch):
    response = Mock()
    response.json.return_value = {"message": {"content": "score json"}}
    client = AsyncMock()
    client.post.return_value = response
    client.__aenter__.return_value = client
    monkeypatch.setattr(backend.httpx, "AsyncClient", Mock(return_value=client))
    raw = await backend._ollama_text_only(policy.local_model, "scorer prompt", "job data", 10,
                                          backend._local_env(policy))
    assert raw.provenance == "ollama:qwen38-local-100k:latest"
    payload = client.post.call_args.kwargs["json"]
    assert "tools" not in payload
    assert payload["think"] is False
    assert payload["options"]["num_ctx"] == 100000
    assert payload["messages"] == [{"role":"system","content":"scorer prompt"},
                                   {"role":"user","content":"job data"}]


@pytest.mark.asyncio
async def test_fallback_resumes_transcript_created_by_failed_local_request(monkeypatch):
    collision, success = process(code=1), process()
    collision.communicate.return_value = (b"", b"Error: Session ID session is already in use.")
    spawn = AsyncMock(side_effect=[collision, success])
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    await backend._invoke_once("claude-sonnet-4-6", "system", "message",
                                ["--session-id", "session"], 180, False, {})
    cmd = spawn.call_args.args
    assert "--session-id" not in cmd
    assert cmd[cmd.index("--resume") + 1] == "session"


@pytest.mark.asyncio
async def test_fallback_gets_only_the_remaining_budget(policy, monkeypatch):
    calls = []
    clock = iter([100.0, 140.0])
    monkeypatch.setattr(backend, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    async def invoke(model, timeout, env):
        calls.append((model, timeout))
        if len(calls) == 1:
            raise TimeoutError()
        return "cloud ok"

    assert await backend._route_request("claude-sonnet-4-6", 100, invoke) == "cloud ok"
    assert calls == [(policy.local_model, 1), ("claude-sonnet-4-6", 60)]


@pytest.mark.asyncio
async def test_no_fallback_when_budget_is_spent(policy, monkeypatch):
    clock = iter([100.0, 400.0])
    monkeypatch.setattr(backend, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    invoke = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await backend._route_request("claude-sonnet-4-6", 300, invoke)
    invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_session_skips_fallback(policy):
    invoke = AsyncMock(side_effect=RuntimeError("claude CLI exit 1: No conversation found with session ID: x"))
    with pytest.raises(RuntimeError, match="No conversation found"):
        await backend._route_request("claude-sonnet-4-6", 300, invoke)
    invoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("claude CLI exit 1: rate limited (HTTP 429)")])
async def test_failed_resume_is_not_retried_in_a_new_session(monkeypatch, error):
    invoke = AsyncMock(side_effect=error)
    monkeypatch.setattr(backend, "_invoke", invoke)
    with pytest.raises(type(error)):
        await backend.call_claude("claude-sonnet-4-6", "system", "message", claude_session_id="old")
    invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_resumed_session_starts_a_new_one(monkeypatch):
    invoke = AsyncMock(side_effect=[RuntimeError("No conversation found with session ID: old"),
                                    ("ok", "new", {})])
    monkeypatch.setattr(backend, "_invoke", invoke)
    result = await backend.call_claude("claude-sonnet-4-6", "system", "message", claude_session_id="old")
    assert result == ("ok", "new", {})
    assert invoke.await_args_list[1].args[3][0] == "--session-id"


@pytest.mark.asyncio
async def test_heartbeat_budget_is_capped(policy, monkeypatch):
    policy.heartbeat_timeout_seconds = 1500
    invoke = AsyncMock(return_value=("ok", "s", {}))
    monkeypatch.setattr(backend, "_invoke", invoke)
    await backend.call_claude("claude-haiku-4-5", "system", "message", is_new_session=True, heartbeat=True)
    assert invoke.await_args.args[4] == 1500


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["", None])
async def test_empty_result_fails_only_on_local_model(monkeypatch, result):
    spawn = AsyncMock(side_effect=lambda *a, **k: process(result))
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(RuntimeError, match="empty response"):
        await backend._invoke_once("m", "system", "message", ["--session-id", "s"], 180, False,
                                    {"ANTHROPIC_BASE_URL": "http://127.0.0.1:11434"})
    text, _, _ = await backend._invoke_once("m", "system", "message", ["--session-id", "s"], 180, False, {})
    assert text == ""


@pytest.mark.asyncio
async def test_per_call_override_skips_local_first(policy):
    attempt = AsyncMock(return_value="cloud")
    assert await backend._route_request("claude-opus-5-5", 180, attempt, local_first=False) == "cloud"
    attempt.assert_awaited_once_with("claude-opus-5-5", 180,
                                     {"PATH": "/bin", "TEST_MARKER": "original"})


@pytest.mark.asyncio
async def test_scorer_local_first_false_sends_scoring_to_claude(policy, monkeypatch):
    from core.jobs.matcher import ClaudeBackend
    seen = {}

    async def fake_text_only(model, system, message, validator=None, local_first=None):
        seen.update(model=model, local_first=local_first)
        return '[{"job_id": 7, "score": 80, "rationale": "r", "missing_skills": ""}]'

    monkeypatch.setattr(backend, "call_claude_text_only", fake_text_only)
    scores = await ClaudeBackend(local_first=False).score_batch(
        "claude-opus-5-5", "resume", [{"id": 7, "title": "Engineer"}])
    assert scores[0]["score"] == 80
    assert seen == {"model": "claude-opus-5-5", "local_first": False}


def search_events(*, error=True, tool="WebSearch"):
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": tool, "id": "search-1"}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "search-1"}]},
         "tool_use_result": {"results": ["Web search error: unavailable"] if error else [
             {"content": [{"title": "Python", "url": "https://docs.python.org"}]}]}},
        {"type": "result", "is_error": False, "result": "Search finished",
         "session_id": "session", "modelUsage": {}},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_flag", ["--session-id", "--resume"])
async def test_search_backend_error_resumes_on_cloud(policy, monkeypatch, session_flag):
    local = process()
    local.communicate.return_value = (json.dumps(search_events()).encode(), b"")
    cloud = process("Verified sources")
    spawn = AsyncMock(side_effect=[local, cloud])
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    result = await backend._invoke("claude-sonnet-4-6", "system", "research request",
                                   [session_flag, "session"], 180, allow_bash=False)
    assert result[0] == "Verified sources"
    first, second = spawn.call_args_list
    assert "--verbose" in first.args
    assert "--verbose" not in second.args
    assert "--session-id" not in second.args
    assert second.args[second.args.index("--resume") + 1] == "session"
    assert second.args[second.args.index("--disallowedTools") + 1] == "Bash"
    assert "ANTHROPIC_BASE_URL" not in second.kwargs["env"]
    continuation = cloud.communicate.call_args.kwargs["input"].decode()
    assert "Retry the failed web research" in continuation
    assert "do not repeat actions" in continuation
    assert first.args[first.args.index("--model") + 1] == policy.local_model


@pytest.mark.asyncio
async def test_successful_verbose_search_stays_local(policy, monkeypatch):
    local = process()
    local.communicate.return_value = (json.dumps(search_events(error=False)).encode(), b"")
    spawn = AsyncMock(return_value=local)
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    result = await request(False)
    assert result[0] == "Search finished"
    spawn.assert_awaited_once()


def test_search_error_detection_ignores_prose_and_other_tools():
    assert not backend._has_search_backend_error(search_events(tool="Read"))
    assert not backend._has_search_backend_error([
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Web search error: unavailable"}]}}
    ])

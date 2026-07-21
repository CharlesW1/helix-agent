"""Tests for cli_backend error sanitization.

Regression guard for the bug where a failed `claude -p` call dumped its entire
raw JSON result blob into the raised RuntimeError, which then propagated verbatim
into user-facing Discord health-alert messages.
"""
from core.cli_backend import _extract_cli_error

# Real failure payloads observed in production (claude CLI writes the JSON to
# STDOUT and leaves STDERR empty for these API-level errors).
SESSION_LIMIT = (
    '{"type":"result","subtype":"success","is_error":true,'
    '"api_error_status":429,"duration_ms":401,"num_turns":1,'
    '"result":"You\'ve hit your session limit · resets 2:50pm (America/Los_Angeles)",'
    '"stop_reason":"stop_sequence","session_id":"40d0a15b-0573-4cbd-9309-bbe93ff3e697",'
    '"total_cost_usd":0,"usage":{"input_tokens":0}}'
)
CONNECTION_CLOSED = (
    '{"type":"result","subtype":"success","is_error":true,"api_error_status":null,'
    '"result":"API Error: Connection closed mid-response. The response above may be incomplete.",'
    '"session_id":"06ab92e6-fcdb-4432-a72e-d2d8c1ed1d16","usage":{"input_tokens":0}}'
)
OAUTH = (
    '{"type":"result","is_error":true,"api_error_status":null,'
    '"result":"Failed to authenticate: OAuth session expired and could not be refreshed",'
    '"session_id":"e9bba68e-ec76-4586-81ce-7373a74f7be2"}'
)

RAW_MARKERS = ('"type":"result"', "session_id", '"usage"', "stop_reason", "duration_ms")


def test_extracts_session_limit_message():
    msg = _extract_cli_error("", SESSION_LIMIT)
    assert "session limit" in msg
    assert "2:50pm" in msg
    for marker in RAW_MARKERS:
        assert marker not in msg


def test_extracts_connection_closed_message():
    msg = _extract_cli_error("", CONNECTION_CLOSED)
    assert "Connection closed mid-response" in msg
    for marker in RAW_MARKERS:
        assert marker not in msg


def test_extracts_oauth_message():
    msg = _extract_cli_error("", OAUTH)
    assert "OAuth session expired" in msg
    for marker in RAW_MARKERS:
        assert marker not in msg


def test_stderr_preferred_when_present():
    msg = _extract_cli_error("  boom: real stderr traceback  ", SESSION_LIMIT)
    assert "boom: real stderr traceback" in msg
    # must not fall through to the JSON blob when stderr carried the error
    assert "session limit" not in msg


def test_unparseable_stdout_is_bounded():
    junk = "x" * 5000
    msg = _extract_cli_error("", junk)
    assert len(msg) <= 400  # never dump an unbounded blob


def test_both_empty_gives_placeholder():
    assert _extract_cli_error("", "") == "unknown error"


def test_result_message_is_length_capped():
    huge = ('{"is_error":true,"result":"' + ("A" * 2000) + '"}')
    msg = _extract_cli_error("", huge)
    assert len(msg) <= 400


import asyncio
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_scorer_path_raises_clean_error():
    """End-to-end: the RuntimeError call_claude_text_only raises on a non-zero
    exit (the string that flows to the Discord health alert) must be clean."""
    from core import cli_backend

    proc = AsyncMock()
    proc.returncode = 1
    proc.communicate.return_value = (SESSION_LIMIT.encode(), b"")  # JSON on stdout, empty stderr
    with patch("core.cli_backend.asyncio.create_subprocess_exec",
               AsyncMock(return_value=proc)):
        with pytest.raises(RuntimeError) as ei:
            await cli_backend.call_claude_text_only("m", "sys", "user")
    text = str(ei.value)
    assert "session limit" in text
    for marker in RAW_MARKERS:
        assert marker not in text

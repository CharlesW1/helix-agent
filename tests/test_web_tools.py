"""Search tool returns bounded source data and propagates backend failures."""
from unittest.mock import Mock

import pytest

from core import web_tools


def test_search_returns_sources_without_model_calls(monkeypatch):
    client = Mock()
    client.text.return_value = [
        {"title": "Python", "href": "https://docs.python.org", "body": "Docs"},
        {"title": "Unsafe", "href": "javascript:alert(1)", "body": "Skip"},
        {"title": "Long", "href": "https://example.org", "body": "x" * 3000},
    ]
    factory = Mock(return_value=client)
    monkeypatch.setattr(web_tools, "DDGS", factory)
    result = web_tools.search(" Python docs ", 3)
    factory.assert_called_once_with(timeout=15)
    client.text.assert_called_once_with("Python docs", max_results=3)
    assert result["query"] == "Python docs"
    assert len(result["sources"]) == 2
    assert result["sources"][0]["url"] == "https://docs.python.org"
    assert len(result["sources"][1]["snippet"]) == 2000


def test_blank_query_rejected():
    with pytest.raises(ValueError, match="blank"):
        web_tools.search("   ")


def test_backend_failure_is_not_reported_as_empty_results(monkeypatch):
    client = Mock()
    client.text.side_effect = RuntimeError("Search provider unavailable")
    monkeypatch.setattr(web_tools, "DDGS", Mock(return_value=client))
    with pytest.raises(RuntimeError, match="unavailable"):
        web_tools.search("Python")


@pytest.mark.asyncio
async def test_mcp_schema_and_validation():
    tools = await web_tools.server.list_tools()
    assert [tool.name for tool in tools] == ["search"]
    assert tools[0].inputSchema["properties"]["max_results"]["maximum"] == 10
    with pytest.raises(Exception, match="validation"):
        await web_tools.server.call_tool("search", {"query": "test", "max_results": 100})

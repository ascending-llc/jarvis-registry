import functools
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import Client
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent

from registry.mcpgw import server as gateway
from registry.mcpgw.tools import search as search_tools
from registry.mcpgw.tools.search import _run_search
from registry_pkgs.core.exceptions import InternalServerException


def _make_ctx(search_entities: AsyncMock) -> MagicMock:
    lifespan_context = SimpleNamespace(search_service=SimpleNamespace(search_entities=search_entities))
    request_state = SimpleNamespace(user={"user_id": "user-probe"})
    request_context = SimpleNamespace(
        lifespan_context=lifespan_context,
        request=SimpleNamespace(state=request_state),
    )
    ctx = MagicMock()
    ctx.request_context = request_context
    return ctx


@pytest.mark.asyncio
async def test_run_search_other_error_reports_generic() -> None:
    search_entities = AsyncMock(side_effect=RuntimeError("boom"))
    ctx = _make_ctx(search_entities)

    with pytest.raises(InternalServerException) as excinfo:
        await _run_search(ctx, "q", 3, "hybrid", ["tool"], "mcp")

    assert "entity discovery failed" in str(excinfo.value)


@pytest.mark.asyncio
async def test_run_search_success_returns_results() -> None:
    search_entities = AsyncMock(return_value={"results": [{"entity_type": "tool"}]})
    ctx = _make_ctx(search_entities)

    result = await _run_search(ctx, "q", 3, "hybrid", ["tool"], "mcp")

    assert result == [{"entity_type": "tool"}]


# ---------------------------------------------------------------------------
# End-to-end: a raised exception from the tool becomes CallToolResult(is_error=True)
# via the real v2 MCPServer -> mcp.Client conversion (production register_tools wrapper).
# The in-process legacy path leaves request_context.request as None, so a thin wrapper injects
# the authenticated user the tool reads at ctx.request_context.request.state.user.
# ---------------------------------------------------------------------------

_PROBE_USER = {"user_id": "user-probe"}


def _inject_user(fn, headers: dict[str, str] | None = None):
    @functools.wraps(fn)
    async def inner(*args, **kwargs):
        ctx = next(v for v in (*args, *kwargs.values()) if isinstance(v, Context))
        ctx.request_context.request = SimpleNamespace(
            state=SimpleNamespace(user=_PROBE_USER),
            headers=headers or {},
        )
        return await fn(*args, **kwargs)

    return inner


async def _call_tool_e2e(
    tool_name: str,
    search_entities: AsyncMock,
    arguments: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> CallToolResult:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_server):
        yield SimpleNamespace(search_service=SimpleNamespace(search_entities=search_entities))

    server = MCPServer("test-mcpgw-search", lifespan=lifespan, subscriptions=False)
    for name, fn in search_tools.get_tools():
        wrapped = gateway._wrap_tool_error_shape(name, _inject_user(fn, headers=headers))
        server.tool(name=name)(wrapped)

    async with Client(server, mode="legacy") as client:
        return await client.call_tool(tool_name, arguments if arguments is not None else {"query": "x", "top_n": 3})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["discover_servers", "discover_agents"])
async def test_discover_tool_reports_generic_error_for_other_failures(tool_name: str) -> None:
    search_entities = AsyncMock(side_effect=RuntimeError("boom"))

    result = await _call_tool_e2e(tool_name, search_entities)

    assert result.is_error is True
    assert "entity discovery failed" in result.content[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "other_tool"),
    [("discover_servers", "discover_agents"), ("discover_agents", "discover_servers")],
)
async def test_discover_tool_empty_results_are_not_errors(tool_name: str, other_tool: str) -> None:
    search_entities = AsyncMock(return_value={"results": []})

    result = await _call_tool_e2e(tool_name, search_entities)

    assert result.is_error is False
    assert result.structured_content == {"result": []}
    assert len(result.content) == 1
    content = result.content[0]
    assert isinstance(content, TextContent)
    for guidance in (
        "No matching",
        "synonyms",
        "broader term",
        "query=''",
        "top_n=20",
        other_tool,
        "after these fallbacks",
    ):
        assert guidance in content.text
    search_entities.assert_awaited_once()


async def _empty_hint(tool_name: str, arguments: dict[str, Any]) -> str:
    result = await _call_tool_e2e(tool_name, AsyncMock(return_value={"results": []}), arguments)
    assert result.is_error is False
    assert result.structured_content == {"result": []}
    content = result.content[0]
    assert isinstance(content, TextContent)
    return content.text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["discover_servers", "discover_agents"])
async def test_discover_tool_empty_survey_does_not_suggest_repeating_it(tool_name: str) -> None:
    text = await _empty_hint(tool_name, {"query": "", "top_n": 20})

    assert "query=''" not in text
    assert "synonyms" not in text
    assert "after these fallbacks" in text


@pytest.mark.asyncio
async def test_discover_tool_empty_query_with_small_top_n_still_suggests_survey() -> None:
    text = await _empty_hint("discover_agents", {"query": "", "top_n": 3})

    assert "query='' and top_n=20" in text
    assert "synonyms" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("type_list", "unsearched", "searched"),
    [
        (["tool"], ["'resource'", "'prompt'"], ["'tool'"]),
        (["tool", "resource"], ["'prompt'"], ["'tool'", "'resource'"]),
    ],
)
async def test_discover_servers_empty_hint_names_unsearched_entity_types(
    type_list: list[str], unsearched: list[str], searched: list[str]
) -> None:
    text = await _empty_hint("discover_servers", {"query": "release notes feed", "type_list": type_list})

    assert "type_list" in text
    for entity_type in unsearched:
        assert entity_type in text
    for entity_type in searched:
        assert entity_type not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("discover_servers", {"query": "x", "type_list": ["tool", "resource", "prompt"]}),
        ("discover_agents", {"query": "x"}),
    ],
)
async def test_discover_tool_empty_hint_omits_type_list_when_nothing_is_unsearched(
    tool_name: str, arguments: dict[str, Any]
) -> None:
    text = await _empty_hint(tool_name, arguments)

    assert "type_list" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "entity"),
    [
        ("discover_servers", {"entity_type": "tool", "tool_name": "list_issues", "server_id": "server-1"}),
        ("discover_agents", {"entity_type": "agent", "agent_id": "agent-1", "description": "Analyze issues"}),
    ],
)
async def test_discover_tool_preserves_nonempty_structured_results(tool_name: str, entity: dict[str, str]) -> None:
    search_entities = AsyncMock(return_value={"results": [entity]})

    result = await _call_tool_e2e(tool_name, search_entities)

    assert result.is_error is False
    assert result.structured_content == {"result": [entity]}
    assert len(result.content) == 1
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert json.loads(content.text) == entity
    search_entities.assert_awaited_once()


@pytest.mark.asyncio
async def test_discover_servers_attaches_server_authored_direct_proxy_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from registry.core.config import settings

    monkeypatch.setattr(settings, "registry_url", "https://jarvis-demo.ascendingdc.com/gateway")
    entity = {"entity_type": "tool", "tool_name": "list_issues", "server_id": "server-1", "path": "/github"}
    search_entities = AsyncMock(return_value={"results": [entity]})

    result = await _call_tool_e2e("discover_servers", search_entities)

    expected = {
        **entity,
        "direct_proxy_url": "https://jarvis-demo.ascendingdc.com/gateway/proxy/server/user-probe/github",
    }
    assert result.is_error is False
    assert result.structured_content == {"result": [expected]}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_path", ["https://evil.example/mcp", "/../admin", "/github?x=1"])
async def test_discover_servers_omits_direct_proxy_url_for_unsafe_path(bad_path: str) -> None:
    entity = {"entity_type": "tool", "tool_name": "list_issues", "server_id": "server-1", "path": bad_path}
    search_entities = AsyncMock(return_value={"results": [entity]})

    result = await _call_tool_e2e("discover_servers", search_entities)

    assert result.is_error is False
    assert result.structured_content == {"result": [entity]}
    assert "direct_proxy_url" not in result.structured_content["result"][0]


@pytest.mark.asyncio
async def test_discover_servers_skips_direct_proxy_url_when_already_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    from registry.core.config import settings

    monkeypatch.setattr(settings, "registry_url", "https://jarvis-demo.ascendingdc.com/gateway")
    github = {"entity_type": "tool", "tool_name": "list_issues", "server_id": "srv-github", "path": "/github"}
    jira = {"entity_type": "tool", "tool_name": "get_ticket", "server_id": "srv-jira", "path": "/jira"}
    slack = {"entity_type": "tool", "tool_name": "post_msg", "server_id": "srv-slack", "path": "/slack"}
    search_entities = AsyncMock(return_value={"results": [github, jira, slack]})

    result = await _call_tool_e2e(
        "discover_servers",
        search_entities,
        headers={"X-Jarvis-Mounted-Servers": "/github, srv-jira"},
    )

    assert result.is_error is False
    items = result.structured_content["result"]
    assert items[0] == {**github, "already_direct_connected": True}
    assert "direct_proxy_url" not in items[0]
    assert items[1] == {**jira, "already_direct_connected": True}
    assert "direct_proxy_url" not in items[1]
    assert items[2] == {
        **slack,
        "direct_proxy_url": "https://jarvis-demo.ascendingdc.com/gateway/proxy/server/user-probe/slack",
    }
    assert "already_direct_connected" not in items[2]

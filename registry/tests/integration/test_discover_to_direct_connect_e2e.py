"""End-to-end integration tests for the discovery -> direct-connect -> execution chain.

Exercises both `/proxy/mcpgw/mcp` and `/proxy/server/{user_id}/{server_path}` in a single
production-shaped FastAPI pod with real `UnifiedAuthMiddleware` and real `mcp.Client` SDK calls:
1. Discover tool & server -> get `connect_downstream_server` prompt -> direct-connect (`initialize`
   with downstream `instructions`, `tools/list`, `tools/call`, `resources/list`, `prompts/list`).
2. Already-connected skip via `X-Jarvis-Mounted-Servers` -> `already_direct_connected: True`,
   no `direct_proxy_url`, direct native execution without repeating setup.
3. Gateway fallback execution: `discover_servers` -> `execute_tool` on `mcpgw` without restart.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from fakeredis import FakeServer
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ResourceLink, TextContent, TextResourceContents

from registry.api import proxy_routes
from registry.core.config import settings
from registry.mcpgw.tools import server as server_tools
from registry_pkgs.models.mcp_resource_capture import RESOURCE_CAPTURE_KEY, create_resource_capture
from tests.integration.test_mcpgw_stateless import (
    SERVER_ID,
    USER_ID,
    _container_stub,
    _make_pod,
    _server_doc,
)
from tests.integration.test_mcpgw_stateless import (
    auth_headers as auth_headers,
)

_GATEWAY_URL = "http://localhost/proxy/mcpgw/mcp"
_DOWNSTREAM_INSTRUCTIONS = "Always list issues before mutating a GitHub repository."


def _mock_downstream_handler(recorded_methods: list[str]):
    def handler(request: httpx2.Request) -> httpx2.Response:
        message = json.loads(request.content)
        method = message["method"]
        recorded_methods.append(method)

        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "github-downstream", "version": "1.0.0"},
                "instructions": _DOWNSTREAM_INSTRUCTIONS,
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "list_issues",
                        "description": "List issues in a GitHub repository",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"repo": {"type": "string"}},
                            "required": ["repo"],
                        },
                        "annotations": {"readOnlyHint": True},
                    }
                ]
            }
        elif method == "tools/call":
            params = message.get("params") or {}
            tool_name = params.get("name")
            if tool_name == "get_readme_link":
                result = {
                    "content": [
                        {"type": "text", "text": "Attached readme"},
                        {
                            "type": "resource_link",
                            "name": "readme",
                            "uri": "github://repo/jarvis/readme",
                            "mimeType": "text/markdown",
                        },
                    ]
                }
            else:
                repo = (params.get("arguments") or {}).get("repo", "unknown")
                result = {"content": [{"type": "text", "text": f"issues:{repo}"}]}
        elif method == "resources/list":
            result = {
                "resources": [
                    {"uri": "github://repo/jarvis/readme", "name": "readme", "mimeType": "text/markdown"},
                ]
            }
        elif method == "resources/read":
            uri = (message.get("params") or {}).get("uri", "")
            result = {
                "contents": [
                    {"uri": uri, "mimeType": "text/markdown", "text": "# Jarvis README"},
                ]
            }
        elif method == "prompts/list":
            result = {
                "prompts": [
                    {"name": "code_review", "description": "Review a pull request"},
                ]
            }
        elif method == "prompts/get":
            language = ((message.get("params") or {}).get("arguments") or {}).get("language", "python")
            result = {
                "description": "Code review template",
                "messages": [
                    {"role": "user", "content": {"type": "text", "text": f"Review this {language} code."}},
                    {"role": "assistant", "content": {"type": "text", "text": "I will review for correctness."}},
                ],
            }
        else:
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                },
            )

        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    return handler


@asynccontextmanager
async def _e2e_pod(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
    *,
    recorded_methods: list[str],
    extra_gateway_headers: dict[str, str] | None = None,
) -> AsyncIterator[tuple[httpx2.AsyncClient, httpx2.AsyncClient]]:
    monkeypatch.setattr(settings, "registry_url", "http://localhost")
    monkeypatch.setattr(settings, "mcpgw_enable_dns_rebinding_protection", False)

    async def passthrough_headers(*, additional_headers: dict[str, str], **_kwargs: Any) -> dict[str, str]:
        return dict(additional_headers)

    monkeypatch.setattr(proxy_routes, "build_authenticated_headers", passthrough_headers)
    monkeypatch.setattr(server_tools, "build_authenticated_headers", passthrough_headers)

    mock_transport = httpx2.MockTransport(_mock_downstream_handler(recorded_methods))
    async with httpx2.AsyncClient(transport=mock_transport) as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=mock_transport)
        container.mcp_proxy_client = downstream
        server = _server_doc()
        server.config["enabled"] = True
        server.config["serverInstructions"] = _DOWNSTREAM_INSTRUCTIONS
        snapshot_resources = [{"uri": "github://repo/jarvis/readme", "name": "readme", "mimeType": "text/markdown"}]
        server.config["resources"] = snapshot_resources
        server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, snapshot_resources)
        server.config["resourceTemplates"] = [
            {
                "uriTemplate": "github://repo/{owner}/{repo}/readme",
                "name": "repo_readme",
                "mimeType": "text/markdown",
            }
        ]
        server.config["prompts"] = [
            {
                "name": "code_review",
                "description": "Review a pull request",
                "arguments": [{"name": "language", "required": True}],
            }
        ]
        container.server_service.extract_server_path = AsyncMock(return_value="/github")
        container.server_service.get_server_by_path = AsyncMock(return_value=server)
        container.server_service.get_server_by_id = AsyncMock(return_value=server)
        container.server_service.list_servers = AsyncMock(return_value=([server], 1))
        container.acl_service.check_user_permission = AsyncMock()
        container.search_service.search_entities = AsyncMock(
            return_value={
                "results": [
                    {
                        "entity_type": "tool",
                        "server_id": SERVER_ID,
                        "server_name": "github",
                        "path": "/github",
                        "tool_name": "list_issues",
                        "description": "List issues in a GitHub repository",
                    }
                ]
            }
        )

        app = _make_pod(container)
        app.state.container = container
        gw_headers = {**auth_headers, **(extra_gateway_headers or {})}
        async with app.router.lifespan_context(app):
            async with (
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://localhost",
                    headers=gw_headers,
                ) as gw_http,
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://localhost",
                    headers=auth_headers,
                ) as direct_http,
            ):
                yield gw_http, direct_http


@pytest.mark.asyncio
async def test_discover_guide_then_direct_connect_lists_and_executes_tool(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
) -> None:
    recorded: list[str] = []
    async with _e2e_pod(monkeypatch, auth_headers, recorded_methods=recorded) as (gw_http, direct_http):
        # 1. Discover target tool & server via mcpgw, then fetch the connect prompt.
        async with Client(streamable_http_client(_GATEWAY_URL, http_client=gw_http), mode="legacy") as gw_client:
            discovered = await gw_client.call_tool("discover_servers", {"query": "github list issues"})
            assert not discovered.is_error
            items = discovered.structured_content["result"]
            assert len(items) == 1
            hit = items[0]
            assert hit["server_id"] == SERVER_ID
            assert hit["tool_name"] == "list_issues"
            direct_proxy_url = hit["direct_proxy_url"]
            assert direct_proxy_url == f"http://localhost/proxy/server/{USER_ID}/github"

            prompt_result = await gw_client.get_prompt(
                "connect_downstream_server",
                {"server_name": hit["server_name"], "direct_proxy_url": direct_proxy_url},
            )
            prompt_text = prompt_result.messages[0].content.text
            assert isinstance(prompt_text, str)
            assert direct_proxy_url in prompt_text
            assert "180 seconds" in prompt_text

            guide_tool_result = await gw_client.call_tool(
                "get_direct_connect_guide",
                {"server_name": hit["server_name"], "direct_proxy_url": direct_proxy_url},
            )
            assert not guide_tool_result.is_error
            assert isinstance(guide_tool_result.content[0], TextContent)
            assert "GLOBAL MCP configuration" in guide_tool_result.content[0].text
            assert direct_proxy_url in guide_tool_result.content[0].text

        # 2. Direct-connect to the discovered server proxy: verify instructions, list_tools, call_tool,
        #    and native resources/prompts passthrough.
        async with Client(
            streamable_http_client(direct_proxy_url, http_client=direct_http),
            mode="legacy",
        ) as direct_client:
            assert direct_client.instructions == _DOWNSTREAM_INSTRUCTIONS

            tools_result = await direct_client.list_tools()
            target_tool = next(tool for tool in tools_result.tools if tool.name == hit["tool_name"])
            assert target_tool.annotations is not None
            assert target_tool.annotations.read_only_hint is True

            call_result = await direct_client.call_tool(target_tool.name, {"repo": "jarvis"})
            assert not call_result.is_error
            assert isinstance(call_result.content[0], TextContent)
            assert call_result.content[0].text == "issues:jarvis"

            resources = await direct_client.list_resources()
            assert [str(res.uri) for res in resources.resources] == ["github://repo/jarvis/readme"]

            prompts = await direct_client.list_prompts()
            assert [prompt.name for prompt in prompts.prompts] == ["code_review"]

    assert recorded == ["initialize", "tools/list", "tools/call", "resources/list", "prompts/list"]


@pytest.mark.asyncio
async def test_discover_marks_already_mounted_server_and_skips_setup(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
) -> None:
    recorded: list[str] = []
    async with _e2e_pod(
        monkeypatch,
        auth_headers,
        recorded_methods=recorded,
        extra_gateway_headers={"X-Jarvis-Mounted-Servers": "/github"},
    ) as (gw_http, direct_http):
        async with Client(streamable_http_client(_GATEWAY_URL, http_client=gw_http), mode="legacy") as gw_client:
            discovered = await gw_client.call_tool("discover_servers", {"query": "github list issues"})
            assert not discovered.is_error
            hit = discovered.structured_content["result"][0]
            assert hit["already_direct_connected"] is True
            assert "direct_proxy_url" not in hit

        # Client skips setup and invokes the already-mounted direct proxy directly.
        direct_url = f"http://localhost/proxy/server/{USER_ID}/github"
        async with Client(streamable_http_client(direct_url, http_client=direct_http), mode="legacy") as direct_client:
            call_result = await direct_client.call_tool(hit["tool_name"], {"repo": "jarvis"})
            assert not call_result.is_error
            assert isinstance(call_result.content[0], TextContent)
            assert call_result.content[0].text == "issues:jarvis"


@pytest.mark.asyncio
async def test_discover_then_gateway_execute_tool_fallback(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
) -> None:
    recorded: list[str] = []
    async with _e2e_pod(monkeypatch, auth_headers, recorded_methods=recorded) as (gw_http, _direct_http):
        async with Client(streamable_http_client(_GATEWAY_URL, http_client=gw_http), mode="legacy") as gw_client:
            discovered = await gw_client.call_tool("discover_servers", {"query": "github list issues"})
            assert not discovered.is_error
            hit = discovered.structured_content["result"][0]

            exec_result = await gw_client.call_tool(
                "execute_tool",
                {
                    "server_id": hit["server_id"],
                    "tool_name": hit["tool_name"],
                    "arguments": {"repo": "jarvis"},
                },
            )
            assert not exec_result.is_error
            assert isinstance(exec_result.content[0], TextContent)
            assert exec_result.content[0].text == "issues:jarvis"

    assert recorded[-1] == "tools/call"


@pytest.mark.asyncio
async def test_mcpgw_native_resources_prompts_resource_link_and_instructions_summary(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
) -> None:
    recorded: list[str] = []
    async with _e2e_pod(monkeypatch, auth_headers, recorded_methods=recorded) as (gw_http, _direct_http):
        async with Client(streamable_http_client(_GATEWAY_URL, http_client=gw_http), mode="legacy") as gw_client:
            # 1. discover_servers includes server_instructions summary.
            discovered = await gw_client.call_tool("discover_servers", {"query": "github list issues"})
            hit = discovered.structured_content["result"][0]
            assert hit["server_instructions"] == _DOWNSTREAM_INSTRUCTIONS

            # 2. Native resources/list & resources/templates/list expose namespaced URIs.
            resources = await gw_client.list_resources()
            expected_uri = f"jarvis://server/{SERVER_ID}/github://repo/jarvis/readme"
            assert [str(r.uri) for r in resources.resources] == [expected_uri]

            templates = await gw_client.list_resource_templates()
            assert [t.uri_template for t in templates.resource_templates] == [
                f"jarvis://server/{SERVER_ID}/github://repo/{{owner}}/{{repo}}/readme"
            ]

            # 3. Native resources/read returns verbatim ReadResourceResult from downstream.
            read_res = await gw_client.read_resource(expected_uri)
            assert len(read_res.contents) == 1
            assert isinstance(read_res.contents[0], TextResourceContents)
            assert read_res.contents[0].text == "# Jarvis README"

            # 4. Native prompts/list exposes built-in + downstream prompts; prompts/get preserves roles.
            prompts = await gw_client.list_prompts()
            assert [p.name for p in prompts.prompts] == ["connect_downstream_server", "github__code_review"]

            prompt_res = await gw_client.get_prompt("github__code_review", {"language": "python"})
            assert [msg.role for msg in prompt_res.messages] == ["user", "assistant"]
            assert isinstance(prompt_res.messages[0].content, TextContent)
            assert "python" in prompt_res.messages[0].content.text

            # 5. Downstream tool returning resource_link is rewritten and readable natively via mcpgw.
            link_call = await gw_client.call_tool(
                "execute_tool",
                {"server_id": SERVER_ID, "tool_name": "get_readme_link", "arguments": {}},
            )
            assert not link_call.is_error
            link_block = link_call.content[1]
            assert isinstance(link_block, ResourceLink)
            assert str(link_block.uri) == expected_uri
            linked_content = await gw_client.read_resource(link_block.uri)
            assert isinstance(linked_content.contents[0], TextResourceContents)
            assert linked_content.contents[0].text == "# Jarvis README"


@pytest.mark.asyncio
async def test_mcpgw_native_lists_deduplicate_mounted_servers(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],  # noqa: F811
) -> None:
    recorded: list[str] = []
    async with _e2e_pod(
        monkeypatch,
        auth_headers,
        recorded_methods=recorded,
        extra_gateway_headers={"X-Jarvis-Mounted-Servers": "/github"},
    ) as (gw_http, _direct_http):
        async with Client(streamable_http_client(_GATEWAY_URL, http_client=gw_http), mode="legacy") as gw_client:
            resources = await gw_client.list_resources()
            assert resources.resources == []
            prompts = await gw_client.list_prompts()
            assert [p.name for p in prompts.prompts] == ["connect_downstream_server"]

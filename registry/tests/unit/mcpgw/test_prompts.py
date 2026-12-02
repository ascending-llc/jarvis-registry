"""Unit and in-process MCP client tests for mcpgw direct-connect prompt and URL helpers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import httpx2
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent

from registry.core.config import settings
from registry.mcpgw import prompts as gateway_prompts
from registry.mcpgw import server as gateway

if TYPE_CHECKING:
    from registry.container import RegistryContainer


@asynccontextmanager
async def _gateway_session() -> AsyncIterator[Client]:
    dependencies = (
        "a2a_client_registry",
        "server_service",
        "mcp_server_repo",
        "a2a_agent_repo",
        "search_service",
        "mcpgw_downstream_response_cache",
        "downstream_era_cache",
        "oauth_service",
        "client_info_store",
        "acl_service",
        "consent_store",
        "pending_consent_store",
    )

    def reject_request(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"Unexpected outgoing request: {request.method} {request.url}")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(reject_request)) as proxy_client:
        container = cast(
            "RegistryContainer",
            SimpleNamespace(mcpgw_downstream_transport=proxy_client, **{name: object() for name in dependencies}),
        )
        app = gateway.create_gateway_mcp_app(container_provider=lambda: container)
        async with Client(app, mode="legacy") as client:
            yield client


def test_build_direct_proxy_url_normalizes_and_anchors_to_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "registry_url", "https://jarvis-demo.ascendingdc.com/gateway/")

    url = gateway_prompts.build_direct_proxy_url("user-123", "/mcp/github/")

    assert url == "https://jarvis-demo.ascendingdc.com/gateway/proxy/server/user-123/mcp/github"


@pytest.mark.parametrize(
    ("user_id", "server_path"),
    [
        (None, "/github"),
        ("", "/github"),
        ("../admin", "/github"),
        ("user/1", "/github"),
        ("user-1", None),
        ("user-1", ""),
        ("user-1", "/"),
        ("user-1", "https://evil.example/mcp"),
        ("user-1", "/../admin"),
        ("user-1", "/github?token=1"),
        ("user-1", "/github;rm -rf /"),
    ],
)
def test_build_direct_proxy_url_rejects_invalid_inputs(user_id: str | None, server_path: str | None) -> None:
    assert gateway_prompts.build_direct_proxy_url(user_id, server_path) is None


def test_parse_mounted_servers_header_matches_ids_and_normalized_paths() -> None:
    mounted = gateway_prompts.parse_mounted_servers_header({"X-Jarvis-Mounted-Servers": " /mcp/github/ , server-42 , "})

    assert gateway_prompts.is_server_already_mounted({"server_id": "server-1", "path": "/mcp/github"}, mounted)
    assert gateway_prompts.is_server_already_mounted({"server_id": "server-42", "path": "/jira"}, mounted)
    assert not gateway_prompts.is_server_already_mounted({"server_id": "server-99", "path": "/slack"}, mounted)


@pytest.mark.asyncio
async def test_connect_downstream_server_prompt_renders_client_agnostic_global_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "registry_url", "https://jarvis-demo.ascendingdc.com/gateway")
    proxy_url = "https://jarvis-demo.ascendingdc.com/gateway/proxy/server/user-42/github"

    async with _gateway_session() as client:
        listed = await client.list_prompts()
        prompt = next(item for item in listed.prompts if item.name == "connect_downstream_server")
        arg_names = [arg.name for arg in (prompt.arguments or [])]
        assert arg_names == ["server_name", "direct_proxy_url"]

        result = await client.get_prompt(
            "connect_downstream_server",
            {"server_name": "github", "direct_proxy_url": proxy_url},
        )

    assert len(result.messages) == 1
    message = result.messages[0]
    assert message.role == "user"
    assert isinstance(message.content, TextContent)
    text = message.content.text
    assert proxy_url in text
    assert '"jarvis-github": {' in text
    assert '"type": "streamableHttp"' in text
    assert "GLOBAL MCP configuration" in text
    assert "MUST be global" in text
    assert "where `mcpgw` is already registered" in text
    assert "skip registration and login" in text
    assert "already_direct_connected: true" in text
    assert "180 seconds" in text
    assert "terminate the pending login process cleanly" in text
    assert "resource_metadata" in text
    assert "mcpgw" in text
    assert "cline_mcp_settings.json" not in text
    assert "codex mcp add" not in text
    assert "claude mcp add" not in text
    assert "list_tools.py" not in text


def test_build_direct_connect_alias_adds_prefix_once() -> None:
    assert gateway_prompts.build_direct_connect_alias("servereverything-test") == "jarvis-servereverything-test"
    assert gateway_prompts.build_direct_connect_alias("jarvis-github") == "jarvis-github"
    assert gateway_prompts.build_direct_connect_alias("jarvis_jira") == "jarvis_jira"
    assert len(gateway_prompts.build_direct_connect_alias("a" * 64)) == 64


@pytest.mark.asyncio
async def test_connect_downstream_server_prompt_includes_discovery_fallback_without_url() -> None:
    async with _gateway_session() as client:
        result = await client.get_prompt(
            "connect_downstream_server",
            {"server_name": "jira"},
        )

    text = result.messages[0].content.text
    assert isinstance(text, str)
    assert 'discover_servers(query="jira")' in text
    assert "GLOBAL MCP configuration" in text


@pytest.mark.asyncio
async def test_get_direct_connect_guide_tool_matches_prompt_and_rejects_bad_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "registry_url", "https://jarvis-demo.ascendingdc.com/gateway")
    proxy_url = "https://jarvis-demo.ascendingdc.com/gateway/proxy/server/user-42/github"

    async with _gateway_session() as client:
        ok = await client.call_tool(
            "get_direct_connect_guide",
            {"server_name": "github", "direct_proxy_url": proxy_url},
        )
        bad = await client.call_tool(
            "get_direct_connect_guide",
            {"server_name": "github", "direct_proxy_url": "https://evil.example/proxy/server/u/github"},
        )

    assert not ok.is_error
    assert isinstance(ok.content[0], TextContent)
    assert "GLOBAL MCP configuration" in ok.content[0].text
    assert "MUST be global" in ok.content[0].text
    assert "immediately propose the edit" in ok.content[0].text
    assert "do NOT defer to a later turn" in ok.content[0].text
    assert proxy_url in ok.content[0].text
    assert "180 seconds" in ok.content[0].text
    assert bad.is_error is True
    assert isinstance(bad.content[0], TextContent)
    assert "Invalid direct-connect argument" in bad.content[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"server_name": "github; rm -rf /"},
        {"server_name": "github", "direct_proxy_url": "https://evil.example/proxy/server/u/github"},
        {"server_name": "github", "direct_proxy_url": "http://localhost:7860/proxy/mcpgw/mcp"},
        {"server_name": "github", "direct_proxy_url": "http://localhost:7860/proxy/server/u/../admin"},
    ],
)
async def test_connect_downstream_server_prompt_rejects_untrusted_arguments(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, str]
) -> None:
    monkeypatch.setattr(settings, "registry_url", "http://localhost:7860")

    async with _gateway_session() as client:
        with pytest.raises(MCPError):
            await client.get_prompt("connect_downstream_server", arguments)

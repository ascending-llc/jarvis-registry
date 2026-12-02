"""Unit tests for mcpgw native resource/prompt codecs, resource_link rewriting, and instructions summaries."""

import pytest
from mcp.types import CallToolResult, ResourceLink, TextContent

from registry.mcpgw.native_primitives import (
    decode_gateway_prompt_name,
    decode_gateway_resource_uri,
    encode_gateway_prompt_name,
    encode_gateway_resource_uri,
    rewrite_tool_result_resource_links,
    summarize_server_instructions,
)


def test_resource_uri_codec_roundtrip_and_idempotency() -> None:
    encoded = encode_gateway_resource_uri("srv-1", "github://repo/jarvis/readme")
    assert encoded == "jarvis://server/srv-1/github://repo/jarvis/readme"
    assert encode_gateway_resource_uri("srv-1", encoded) == encoded
    assert decode_gateway_resource_uri(encoded) == ("srv-1", "github://repo/jarvis/readme")


def test_resource_uri_codec_preserves_rfc6570_templates() -> None:
    template = "github://repo/{owner}/{repo}/readme"
    encoded = encode_gateway_resource_uri("srv-1", template)
    assert encoded == f"jarvis://server/srv-1/{template}"
    assert decode_gateway_resource_uri(encoded) == ("srv-1", template)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "github://repo/jarvis/readme",
        "jarvis://server/",
        "jarvis://server/srv-1/",
        "jarvis://server/../github://x",
        "jarvis://server/bad id/github://x",
    ],
)
def test_decode_gateway_resource_uri_rejects_invalid(bad_uri: str) -> None:
    assert decode_gateway_resource_uri(bad_uri) is None


@pytest.mark.parametrize(
    ("server_path", "prompt_name", "expected"),
    [
        ("/github", "code_review", "github__code_review"),
        ("/mcp/github", "code_review", "mcp~github__code_review"),
    ],
)
def test_prompt_name_codec_roundtrip(server_path: str, prompt_name: str, expected: str) -> None:
    encoded = encode_gateway_prompt_name(server_path, prompt_name)
    assert encoded == expected
    assert decode_gateway_prompt_name(encoded) == (server_path, prompt_name)


@pytest.mark.parametrize("bad_name", ["connect_downstream_server", "__only_prompt", "github__", "..__review"])
def test_decode_gateway_prompt_name_rejects_invalid(bad_name: str) -> None:
    assert decode_gateway_prompt_name(bad_name) is None


def test_summarize_server_instructions_truncates_cleanly() -> None:
    assert summarize_server_instructions(None) is None
    assert summarize_server_instructions("   ") is None
    assert summarize_server_instructions("  Use list_issues first.  ") == "Use list_issues first."

    long_text = "a" * 600
    summary = summarize_server_instructions(long_text)
    assert summary is not None
    assert len(summary) == 500
    assert summary.endswith("...")


def test_rewrite_tool_result_resource_links_only_rewrites_links() -> None:
    result = CallToolResult(
        content=[
            TextContent(type="text", text="See attached readme"),
            ResourceLink(type="resource_link", name="readme", uri="github://repo/jarvis/readme"),
        ]
    )

    rewritten = rewrite_tool_result_resource_links(result, "srv-1")

    assert rewritten.content[0] == TextContent(type="text", text="See attached readme")
    link = rewritten.content[1]
    assert isinstance(link, ResourceLink)
    assert str(link.uri) == "jarvis://server/srv-1/github://repo/jarvis/readme"


@pytest.mark.asyncio
async def test_read_resource_impl_unwraps_matching_gateway_uri_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from registry.core.mcp_downstream import ResourceRead
    from registry.mcpgw.tools import server as server_tools

    captured: list[tuple[ResourceRead, str]] = []

    async def fake_execute(ctx, operation, server_id, *, metrics_ctx, render=None):
        captured.append((operation, server_id))
        return CallToolResult(content=[TextContent(type="text", text="ok")])

    monkeypatch.setattr(server_tools, "_execute_server_operation", AsyncMock(side_effect=fake_execute))

    await server_tools.read_resource_impl(None, "srv-1", "jarvis://server/srv-1/demo://resource/dynamic/text/2")
    await server_tools.read_resource_impl(None, "srv-1", "jarvis://server/srv-other/demo://resource/dynamic/text/2")

    assert captured[0] == (ResourceRead("demo://resource/dynamic/text/2"), "srv-1")
    assert captured[1] == (ResourceRead("jarvis://server/srv-other/demo://resource/dynamic/text/2"), "srv-1")

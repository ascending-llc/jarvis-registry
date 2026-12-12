from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    ReadResourceRequestParams,
    ReadResourceResult,
    TextContent,
    TextResourceContents,
)

from registry.mcpgw import create_gateway_mcp_app, native
from registry.mcpgw.tools.types import get_meta_field
from registry_pkgs.core.exceptions import InternalServerException

SERVER_ID = "abcdef01" * 3
LINK = f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc"


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_native_handler_registered_and_empty_lists(version: str) -> None:
    mcp = create_gateway_mcp_app(container_provider=lambda: None)
    lowlevel = mcp._lowlevel_server
    assert lowlevel.get_request_handler("resources/read").handler.func is native._read_resource
    capabilities = lowlevel.get_capabilities(protocol_version=version).resources
    assert capabilities.subscribe is False
    assert capabilities.list_changed is False
    assert await mcp.list_resources() == []
    assert await mcp.list_resource_templates() == []


@pytest.mark.parametrize("uri", ["test://doc", LINK + "#"])
async def test_invalid_uri_precedes_pipeline(uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = AsyncMock()
    monkeypatch.setattr(native, "execute_server_operation", pipeline)
    metrics = native.ResourceAccessMetricsContext()
    monkeypatch.setattr(native, "ResourceAccessMetricsContext", lambda: metrics)
    with pytest.raises(MCPError) as caught:
        await native._read_resource(MagicMock(), ReadResourceRequestParams(uri=uri), mcp=MagicMock())
    assert caught.value.code == -32602
    assert caught.value.data == {"uri": uri}
    assert "read_resource tool with its server_id" in caught.value.message
    assert metrics.error_type == "invalid_gateway_uri"
    pipeline.assert_not_awaited()


@pytest.mark.parametrize(
    "contents",
    [[], [TextResourceContents(uri="demo://text", text="text"), BlobResourceContents(uri="demo://blob", blob="AQID")]],
)
def test_native_renderer_preserves_contents_and_merges_meta(contents: list) -> None:
    server = SimpleNamespace(id=SERVER_ID, path="/demo")
    provenance = get_meta_field(True, SERVER_ID, "/demo")
    downstream = ReadResourceResult(
        contents=contents, _meta={**dict.fromkeys(provenance, "wrong"), "app": "kept", "io.mcp/private": 1}
    )
    rendered = native._render_native_resource(downstream, server)
    assert rendered.contents == contents
    assert rendered.meta == {"app": "kept", **provenance}


@pytest.mark.parametrize(
    "classification,code",
    [
        ("server_not_found", -32602),
        ("access_denied", -32602),
        ("unauthenticated", -32603),
        ("acl_lookup_failed", -32603),
        ("authorization_declined", -32603),
        ("unsupported_transport", -32603),
        ("downstream_auth_changed", -32603),
        ("downstream_auth_rejected", -32603),
        ("downstream_input_required", -32603),
    ],
)
def test_classified_gateway_error(classification: str, code: int) -> None:
    result = CallToolResult(
        content=[TextContent(type="text", text=value) for value in ("first", "second")], is_error=True
    )
    error = native.gateway_error_to_mcp_error(result, classification)
    assert (error.code, error.message) == (code, "first\nsecond")


def test_gateway_error_without_text_uses_default_message() -> None:
    error = native.gateway_error_to_mcp_error(CallToolResult(content=[], is_error=True), "unauthenticated")
    assert (error.code, error.message) == (-32603, native._DEFAULT_GATEWAY_ERROR_MESSAGE)


@pytest.mark.parametrize(
    "exc,code", [(InternalServerException("gateway failed"), -32603), (MCPError(-32081, "downstream failed"), -32081)]
)
async def test_pipeline_exception(exc: Exception, code: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "execute_server_operation", AsyncMock(side_effect=exc))
    with pytest.raises(MCPError) as caught:
        await native._read_resource(MagicMock(), ReadResourceRequestParams(uri=LINK), mcp=MagicMock())
    assert caught.value.code == code
    assert caught.value.message == str(exc)

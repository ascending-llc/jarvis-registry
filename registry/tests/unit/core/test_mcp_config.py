"""Unit tests for MCP transport configuration helpers."""

from typing import Any

import pytest

from registry.core.mcp_config import MCPTransport, network_transport


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, MCPTransport.STREAMABLE_HTTP),
        ({}, MCPTransport.STREAMABLE_HTTP),
        ({"type": None}, MCPTransport.STREAMABLE_HTTP),
        ({"type": ""}, MCPTransport.STREAMABLE_HTTP),
        ({"type": "http"}, MCPTransport.STREAMABLE_HTTP),
        ({"type": "streamable-http"}, MCPTransport.STREAMABLE_HTTP),
        ({"type": "sse"}, MCPTransport.SSE),
        ({"type": "stdio"}, None),
        ({"type": "websocket"}, None),
        ({"type": 123}, None),
    ],
)
def test_network_transport(config: dict[str, Any] | None, expected: MCPTransport | None) -> None:
    assert network_transport(config) is expected

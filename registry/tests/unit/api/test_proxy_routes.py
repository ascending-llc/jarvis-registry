"""Tests for ObjectId validation in the dynamic proxy GET/POST handlers.

The spec required updating proxy-route assertions for the new {user_id}/{server_path} URL
format. These tests verify that both handlers reject non-ObjectId user_id values with a
400 and a ``{"detail": ...}`` body before any further processing occurs.
"""

import asyncio
import gzip
import json
import logging
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import ANY, AsyncMock, Mock, call
from uuid import UUID

import httpx2
import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException, Response
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.requests import Request

from registry.api import proxy_routes
from registry.api.proxy_routes import (
    _serve_managed_agent_card,
    dynamic_mcp_get_proxy,
    dynamic_mcp_post_proxy,
    http_json_proxy,
    jsonrpc_proxy,
    managed_agent_card,
    managed_agent_card_well_known_alias,
    router,
)
from registry.constants import ProxyOutcome, SseStreamEnd, UrlElicitationInputKey
from registry.core.config import settings
from registry.core.proxy_call import ProxyCall
from registry.services.generated_token_policy import INTERACTIVE_CLIENT_ID
from registry_pkgs.core import a2a_http
from registry_pkgs.core.consent_store import ConsentStore, PendingConsentStore
from registry_pkgs.core.egress import per_call_a2a_client, per_call_httpx2_client
from registry_pkgs.core.exceptions import (
    DownstreamAuthRejectedException,
    InternalServerException,
    UrlElicitationRequiredException,
)
from registry_pkgs.federation.provider_endpoints import AgentCoreHostNotAllowedError
from registry_pkgs.models.a2a_agent import NoSupportedTransportError
from registry_pkgs.models.enums import AgentCoreRuntimeAccessMode, McpAuthMode
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.testing.federation_metadata import make_azure_foundry_metadata

VALID_OBJECT_ID = "507f1f77bcf86cd799439011"
INVALID_USER_IDS = ["mcpgw", "not-an-objectid", "123", ""]

_AUTH_CONTEXT = {
    "auth_method": "bearer",
    "user_id": VALID_OBJECT_ID,
    "username": "test",
    "client_id": INTERACTIVE_CLIENT_ID,
}


def _make_server(
    *,
    enabled: object = True,
    auth_mode: McpAuthMode = McpAuthMode.NONE,
    transport: str = "streamable-http",
    disabled_tools: list[str] | None = None,
):
    config: dict[str, Any] = {"enabled": enabled, "type": transport, "url": "https://example.com/mcp"}
    return SimpleNamespace(
        id=PydanticObjectId(),
        mcp_auth_mode=auth_mode,
        path="/github",
        serverName="github",
        config=config,
        is_enabled=ExtendedMCPServer.is_enabled.fget(SimpleNamespace(config=config)),
        registryDisabledTools=disabled_tools or [],
        is_tool_disabled=lambda tool_name: tool_name in (disabled_tools or []),
    )


def _server_service(server):
    service = AsyncMock()
    service.extract_server_path.return_value = "/github"
    service.get_server_by_path.return_value = server
    return service


def _acl_service(*, denied: bool = False):
    service = AsyncMock()
    if denied:
        service.check_user_permission.side_effect = HTTPException(status_code=403)
    else:
        service.check_user_permission.return_value = None
    return service


def _consent_store(*, has_server_consent: bool = True) -> Mock:
    store = Mock(spec=ConsentStore)
    store.has_server_consent.return_value = has_server_consent
    return store


def _post_request(user_id: str, server_path: str = "github") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": f"/proxy/server/{user_id}/{server_path}",
        "query_string": b"",
        "headers": [],
        "path_params": {"user_id": user_id, "server_path": server_path},
    }
    return Request(scope, receive=_proxy_receive())


def _get_request(user_id: str, server_path: str = "github") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": f"/proxy/server/{user_id}/{server_path}",
        "query_string": b"",
        "headers": [(b"accept", b"text/event-stream")],
        "path_params": {"user_id": user_id, "server_path": server_path},
    }
    return Request(scope)


def _a2a_request(method: str = "POST") -> Request:
    scope = {
        "type": "http",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/gateway/proxy/a2a/test-agent",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer caller-token")],
        "path_params": {"agent_path": "test-agent"},
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive=receive)


def _a2a_agent():
    return SimpleNamespace(
        id=PydanticObjectId(),
        path="test-agent",
        config=SimpleNamespace(enabled=True, runtimeAccess=None, url=None),
        card=SimpleNamespace(url="https://agent.example.com/a2a"),
        federationMetadata=make_azure_foundry_metadata(),
    )


def _managed_card_service(agent: object | None, card: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        get_agent_by_path=AsyncMock(return_value=agent),
        build_managed_agent_card=Mock(return_value=card or {"name": "Managed Agent"}),
    )


async def test_managed_agent_card_routes_return_byte_identical_content() -> None:
    agent = _a2a_agent()
    service = _managed_card_service(agent, {"name": "Managed Agent", "preferredTransport": "JSONRPC"})

    primary = await managed_agent_card("test-agent", service)
    alias = await managed_agent_card_well_known_alias("test-agent", service)

    assert primary.status_code == 200
    assert primary.body == alias.body
    assert service.get_agent_by_path.await_count == 2
    assert service.build_managed_agent_card.call_args_list == [call(agent), call(agent)]


@pytest.mark.parametrize(
    "agent",
    [
        None,
        SimpleNamespace(config=None),
        SimpleNamespace(config=SimpleNamespace(enabled=False)),
    ],
    ids=["not-found", "missing-config", "disabled"],
)
async def test_managed_agent_card_returns_indistinguishable_not_found(agent: object | None) -> None:
    service = _managed_card_service(agent)

    response = await _serve_managed_agent_card("test-agent", service)

    assert response.status_code == 404
    assert response.body == b'{"detail":"A2A agent not found"}'
    service.build_managed_agent_card.assert_not_called()


async def test_managed_agent_card_is_available_for_enabled_iam_agent() -> None:
    agent = SimpleNamespace(
        config=SimpleNamespace(
            enabled=True,
            runtimeAccess=SimpleNamespace(mode=AgentCoreRuntimeAccessMode.IAM),
        )
    )
    service = _managed_card_service(agent)

    response = await _serve_managed_agent_card("iam-agent", service)

    assert response.status_code == 200
    service.build_managed_agent_card.assert_called_once_with(agent)


async def test_managed_agent_card_maps_unsupported_legacy_transport_to_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = _a2a_agent()
    service = _managed_card_service(agent)
    service.build_managed_agent_card.side_effect = NoSupportedTransportError("legacy gRPC-only card")

    with caplog.at_level(logging.ERROR, logger="registry.api.proxy_routes"):
        response = await _serve_managed_agent_card("legacy-agent", service)

    assert response.status_code == 500
    assert response.body == b'{"detail":"Internal server error"}'
    assert "legacy-agent" in caplog.text
    assert "legacy gRPC-only card" not in response.body.decode()


def test_managed_agent_card_routes_are_registered_before_http_json_catch_all() -> None:
    paths = [route.path for route in router.routes]
    catch_all_index = paths.index("/a2a/{agent_path}/{http_json_path:path}")

    assert paths.index("/a2a/{agent_path}/agent-card.json") < catch_all_index
    assert paths.index("/a2a/{agent_path}/.well-known/agent-card.json") < catch_all_index


@pytest.mark.parametrize("user_id", INVALID_USER_IDS)
async def test_post_proxy_rejects_invalid_user_id(user_id):
    resp = await dynamic_mcp_post_proxy(
        request=_post_request(user_id),
        user_id=user_id,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=Mock(),
        oauth_service=Mock(),
        proxy_client=Mock(),
    )
    assert resp.status_code == 400

    body = json.loads(resp.body)
    assert "detail" in body
    assert "error" not in body


@pytest.mark.parametrize("user_id", INVALID_USER_IDS)
async def test_get_proxy_rejects_invalid_user_id(user_id):
    resp = await dynamic_mcp_get_proxy(
        request=_get_request(user_id),
        user_id=user_id,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=Mock(),
        oauth_service=Mock(),
        proxy_client=Mock(),
    )
    assert resp.status_code == 400

    body = json.loads(resp.body)
    assert "detail" in body
    assert "error" not in body


async def test_post_proxy_does_not_reject_valid_object_id(monkeypatch):
    """A valid ObjectId must not be rejected at the user_id guard — processing continues."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )
    monkeypatch.setattr("registry.api.proxy_routes._is_notification", Mock(return_value=False))
    monkeypatch.setattr("registry.api.proxy_routes._extract_request_id", Mock(return_value=1))

    mock_server_service = AsyncMock()
    mock_server_service.extract_server_path.return_value = None

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=mock_server_service,
        oauth_service=Mock(),
        proxy_client=Mock(),
    )
    # ObjectId guard would produce {"detail": "...invalid user ID..."}.
    # Any other response (e.g. 404 for unknown server) means the guard passed.
    if resp.status_code == 400:
        body = json.loads(resp.body)
        assert "invalid user ID" not in body.get("detail", "")


async def test_post_proxy_acl_denied_returns_jsonrpc_error(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(denied=True),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert body["result"]["isError"] is True
    assert "Access denied" in body["result"]["content"][0]["text"]


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
async def test_post_proxy_acl_denied_returns_jsonrpc_error_for_handshake(monkeypatch, method):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": method, "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(denied=True),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert "result" not in body
    assert body["error"]["code"] == -32003
    assert "Access denied" in body["error"]["message"]


async def test_post_proxy_acl_allowed_continues(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled=False)),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
    )

    body = json.loads(resp.body)
    assert body["result"]["isError"] is True
    assert "Access denied" not in body["result"]["content"][0]["text"]


async def test_post_proxy_rejects_non_string_method(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": 123, "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    # A malformed method is a protocol error, so it comes back as a JSON-RPC error, not a result.
    assert "result" not in body
    assert body["error"]["code"] == -32600
    assert "'method'" in body["error"]["message"]


async def test_post_proxy_without_server_consent_returns_url_elicitation(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )
    pending_store = Mock(spec=PendingConsentStore)
    consent_store = _consent_store(has_server_consent=False)
    auth_context = {**_AUTH_CONTEXT, "client_id": INTERACTIVE_CLIENT_ID}

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=auth_context,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=consent_store,
        pending_store=pending_store,
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert body["error"]["code"] == -32042
    assert body["error"]["data"]["elicitations"][0]["mode"] == "url"
    assert "/consent/server?nonce=" in body["error"]["data"]["elicitations"][0]["url"]
    UUID(body["error"]["data"]["elicitations"][0]["elicitationId"])
    pending_store.save.assert_awaited_once()
    _, pending = pending_store.save.await_args.args
    assert pending == {
        "consent_flow": "server",
        "user_id": VALID_OBJECT_ID,
        "client_id": INTERACTIVE_CLIENT_ID,
        "server_path": "/github",
    }
    consent_store.has_server_consent.assert_awaited_once_with(
        VALID_OBJECT_ID,
        INTERACTIVE_CLIENT_ID,
        "/github",
    )


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
async def test_post_proxy_without_server_consent_allows_handshake_methods(monkeypatch, method):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": method, "id": 1}),
    )
    consent_store = _consent_store(has_server_consent=False)

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled=False)),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=consent_store,
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    # Handshake methods have a fixed result schema, so a refusal must be a JSON-RPC error — not an
    # isError-shaped result, which the client would reject as an invalid initialize/tools-list result.
    assert "result" not in body
    assert body["error"]["code"] == -32003
    assert "disabled" in body["error"]["message"].lower()
    consent_store.has_server_consent.assert_not_awaited()


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
async def test_post_proxy_wrong_transport_returns_jsonrpc_error_for_handshake(monkeypatch, method):
    """A non-streamable-http server reached via the direct proxy must refuse handshake methods with a
    JSON-RPC error carrying an actionable message — not an isError result the client can't validate
    as an initialize/tools-list result"""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": method, "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(transport="sse")),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert "result" not in body
    assert body["error"]["code"] == -32003
    # The message names the configured transport and tells the user how to fix it.
    assert "sse" in body["error"]["message"]
    assert "streamable-http" in body["error"]["message"]


async def test_post_proxy_wrong_transport_returns_iserror_result_for_tools_call(monkeypatch):
    """The same refusal on tools/call stays an isError result so the agent reads it as tool output
    (isError is a CallToolResult field, legal only for tools/call)."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(transport="sse")),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "sse" in body["result"]["content"][0]["text"]


async def test_post_proxy_disabled_tool_refuses_tools_call_before_forwarding(monkeypatch):
    """A tool the server owner disabled in the registry must not execute through the direct
    proxy either — the same policy the gateway's execute_tool already enforces."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(
            return_value={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": "delete_repo", "arguments": {"owner": "org"}},
            }
        ),
    )
    forward = AsyncMock(return_value=Response(status_code=500))
    monkeypatch.setattr("registry.api.proxy_routes.proxy_to_mcp_server", forward)

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(disabled_tools=["delete_repo"])),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "delete_repo" in body["result"]["content"][0]["text"]
    assert "disabled" in body["result"]["content"][0]["text"].lower()
    forward.assert_not_called()


async def test_post_proxy_enabled_tool_still_forwards(monkeypatch):
    """tools/call for a tool that is not disabled still reaches the forwarding path."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(
            return_value={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": "list_repos", "arguments": {}},
            }
        ),
    )
    forward = AsyncMock(return_value=Response(status_code=200))
    monkeypatch.setattr("registry.api.proxy_routes.proxy_to_mcp_server", forward)

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(disabled_tools=["delete_repo"])),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
        pending_store=Mock(spec=PendingConsentStore),
    )

    assert resp.status_code == 200
    forward.assert_awaited_once()


async def test_post_proxy_disabled_tools_do_not_gate_handshake_methods(monkeypatch):
    """initialize / tools/list carry no tool_name, so a disabled tool never blocks them;
    whether the proxy should also filter tools/list responses is out of scope for this gate."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/list", "id": 1}),
    )
    forward = AsyncMock(return_value=Response(status_code=200))
    monkeypatch.setattr("registry.api.proxy_routes.proxy_to_mcp_server", forward)

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(disabled_tools=["delete_repo"])),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(),
        pending_store=Mock(spec=PendingConsentStore),
    )

    assert resp.status_code == 200
    forward.assert_awaited_once()


async def test_post_proxy_disabled_tool_refused_before_consent_gate(monkeypatch):
    """The tool gate runs before the consent check, as it does on the gateway: a client that has
    not consented yet is refused outright instead of being sent through consent for a call that
    cannot succeed."""
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(
            return_value={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": "delete_repo", "arguments": {"owner": "org"}},
            }
        ),
    )
    forward = AsyncMock(return_value=Response(status_code=500))
    monkeypatch.setattr("registry.api.proxy_routes.proxy_to_mcp_server", forward)
    pending_store = Mock(spec=PendingConsentStore)
    consent_store = _consent_store(has_server_consent=False)
    auth_context = {**_AUTH_CONTEXT, "client_id": INTERACTIVE_CLIENT_ID}

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=auth_context,
        server_service=_server_service(_make_server(disabled_tools=["delete_repo"])),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=consent_store,
        pending_store=pending_store,
    )

    body = json.loads(resp.body)
    # The refusal is the isError "disabled" result...
    assert resp.status_code == 200
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "delete_repo" in body["result"]["content"][0]["text"]
    assert "disabled" in body["result"]["content"][0]["text"].lower()
    # ...not a consent / URL elicitation response...
    consent_store.has_server_consent.assert_not_awaited()
    pending_store.save.assert_not_awaited()
    # ...and nothing reaches the downstream server.
    forward.assert_not_called()


async def test_post_proxy_headless_agent_bypasses_server_consent(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )
    consent_store = _consent_store(has_server_consent=False)
    pending_store = Mock(spec=PendingConsentStore)
    auth_context = {**_AUTH_CONTEXT, "client_id": settings.headless_agent_client_id}

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=auth_context,
        server_service=_server_service(_make_server(enabled=False)),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=consent_store,
        pending_store=pending_store,
    )

    body = json.loads(resp.body)
    assert "disabled" in body["result"]["content"][0]["text"].lower()
    consent_store.has_server_consent.assert_not_awaited()
    pending_store.save.assert_not_awaited()


async def test_post_proxy_refuses_non_bool_enabled_string(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {"name": "search"}}),
    )
    forward = AsyncMock()
    monkeypatch.setattr(proxy_routes, "proxy_to_mcp_server", forward)

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled="true")),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
        consent_store=_consent_store(has_server_consent=True),
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert body["result"]["isError"] is True
    assert "is disabled" in body["result"]["content"][0]["text"]
    forward.assert_not_awaited()


async def test_post_proxy_headless_agent_still_enforces_acl(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/call", "id": 1}),
    )
    consent_store = _consent_store(has_server_consent=False)
    auth_context = {**_AUTH_CONTEXT, "client_id": settings.headless_agent_client_id}

    resp = await dynamic_mcp_post_proxy(
        request=_post_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=auth_context,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(denied=True),
        consent_store=consent_store,
        pending_store=Mock(spec=PendingConsentStore),
    )

    body = json.loads(resp.body)
    assert body["result"]["isError"] is True
    assert "Access denied" in body["result"]["content"][0]["text"]
    consent_store.has_server_consent.assert_not_awaited()


async def test_get_proxy_acl_denied_returns_403():
    resp = await dynamic_mcp_get_proxy(
        request=_get_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server()),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(denied=True),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 403
    assert "Access denied" in body["detail"]


async def test_get_proxy_acl_allowed_continues():
    resp = await dynamic_mcp_get_proxy(
        request=_get_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled=False)),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 404
    assert "disabled" in body["detail"].lower()


async def test_get_proxy_refuses_non_bool_enabled_string():
    resp = await dynamic_mcp_get_proxy(
        request=_get_request(VALID_OBJECT_ID),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled="true")),
        oauth_service=Mock(),
        proxy_client=Mock(),
        acl_service=_acl_service(),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 404
    assert "disabled" in body["detail"].lower()


@pytest.mark.parametrize(
    "client_id",
    [INTERACTIVE_CLIENT_ID, settings.headless_agent_client_id, "mcp-client-dcr"],
)
async def test_jsonrpc_proxy_gets_client_from_a2a_client_registry(monkeypatch, client_id):
    agent = _a2a_agent()
    proxy_client = Mock()
    registry = SimpleNamespace(get_client=AsyncMock(return_value=proxy_client))
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock(return_value=agent))
    acl_service = SimpleNamespace(check_user_permission=AsyncMock(return_value=None))
    forward = AsyncMock(return_value=Mock(status_code=200))
    request = _a2a_request()
    monkeypatch.setattr("registry.api.proxy_routes._forward_a2a", forward)

    response = await jsonrpc_proxy(
        request=request,
        agent_path="test-agent",
        user_context={**_AUTH_CONTEXT, "client_id": client_id},
        a2a_agent_service=a2a_agent_service,
        acl_service=acl_service,
        a2a_client_registry=registry,
    )

    assert response.status_code == 200
    registry.get_client.assert_awaited_once_with(agent)
    forward.assert_awaited_once_with(
        request, "https://agent.example.com/a2a", proxy_client, "test-agent", is_jsonrpc=True
    )


@pytest.mark.parametrize(
    "client_id",
    [INTERACTIVE_CLIENT_ID, settings.headless_agent_client_id, "mcp-client-dcr"],
)
async def test_http_json_proxy_gets_client_from_a2a_client_registry(monkeypatch, client_id):
    agent = _a2a_agent()
    proxy_client = Mock()
    registry = SimpleNamespace(get_client=AsyncMock(return_value=proxy_client))
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock(return_value=agent))
    acl_service = SimpleNamespace(check_user_permission=AsyncMock(return_value=None))
    forward = AsyncMock(return_value=Mock(status_code=200))
    request = _a2a_request(method="GET")
    monkeypatch.setattr("registry.api.proxy_routes._forward_a2a", forward)

    response = await http_json_proxy(
        request=request,
        agent_path="test-agent",
        http_json_path="tasks/1",
        user_context={**_AUTH_CONTEXT, "client_id": client_id},
        a2a_agent_service=a2a_agent_service,
        acl_service=acl_service,
        a2a_client_registry=registry,
    )

    assert response.status_code == 200
    registry.get_client.assert_awaited_once_with(agent)
    forward.assert_awaited_once_with(request, "https://agent.example.com/a2a/tasks/1", proxy_client, "test-agent")


@pytest.mark.parametrize("bad_path", ["../../x", "%2e%2e/x", "..;/x"])
async def test_http_json_proxy_rejects_invalid_path_before_lookup(bad_path: str) -> None:
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock())
    acl_service = SimpleNamespace(check_user_permission=AsyncMock())
    registry = SimpleNamespace(get_client=AsyncMock())

    response = await http_json_proxy(
        request=_a2a_request(method="POST"),
        agent_path="test-agent",
        http_json_path=bad_path,
        user_context=_AUTH_CONTEXT,
        a2a_agent_service=a2a_agent_service,
        acl_service=acl_service,
        a2a_client_registry=registry,
    )

    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "Invalid A2A path"}
    a2a_agent_service.get_agent_by_path.assert_not_awaited()
    acl_service.check_user_permission.assert_not_awaited()
    registry.get_client.assert_not_awaited()


async def test_http_json_proxy_logs_rejected_path_with_repr_escaping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock())
    acl_service = SimpleNamespace(check_user_permission=AsyncMock())
    registry = SimpleNamespace(get_client=AsyncMock())

    with caplog.at_level(logging.WARNING, logger="registry.api.proxy_routes"):
        response = await http_json_proxy(
            request=_a2a_request(method="POST"),
            agent_path="test-agent",
            http_json_path="v1/card\ninjected",
            user_context=_AUTH_CONTEXT,
            a2a_agent_service=a2a_agent_service,
            acl_service=acl_service,
            a2a_client_registry=registry,
        )

    assert response.status_code == 400
    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning_records) == 1
    message = warning_records[0].getMessage()
    assert VALID_OBJECT_ID in message
    assert "\\n" in message
    assert "\n" not in message


async def test_http_json_proxy_returns_400_for_base_url_with_query_string() -> None:
    agent = _a2a_agent()
    agent.card.url = "https://agent.example.com/a2a?x=1"
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock(return_value=agent))
    acl_service = SimpleNamespace(check_user_permission=AsyncMock(return_value=None))
    registry = SimpleNamespace(get_client=AsyncMock(side_effect=RuntimeError("client construction failed")))

    response = await http_json_proxy(
        request=_a2a_request(method="GET"),
        agent_path="test-agent",
        http_json_path="v1/card",
        user_context=_AUTH_CONTEXT,
        a2a_agent_service=a2a_agent_service,
        acl_service=acl_service,
        a2a_client_registry=registry,
    )

    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "Invalid A2A path"}
    registry.get_client.assert_not_awaited()


def test_http_json_proxy_route_methods_exclude_put() -> None:
    route = next(r for r in router.routes if r.path == "/a2a/{agent_path}/{http_json_path:path}")
    assert route.methods == {"GET", "POST", "DELETE"}


@pytest.mark.parametrize(
    "base_url",
    [
        "https://acct.services.ai.azure.com/api/projects/p1/agents/a1/endpoint/protocols/a2a",
        (
            "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
            "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A123456789012%3Aruntime%2Fa/invocations"
        ),
    ],
    ids=["foundry", "agentcore"],
)
async def test_http_json_proxy_end_to_end_wire_check(base_url: str) -> None:
    recorded: list[a2a_http.Request] = []

    def handler(req: a2a_http.Request) -> a2a_http.Response:
        recorded.append(req)
        return a2a_http.Response(200, json={"ok": True})

    agent = _a2a_agent()
    agent.card.url = base_url
    a2a_agent_service = SimpleNamespace(get_agent_by_path=AsyncMock(return_value=agent))
    acl_service = SimpleNamespace(check_user_permission=AsyncMock(return_value=None))

    async with a2a_http.AsyncClient(transport=a2a_http.MockTransport(handler)) as client:
        registry = SimpleNamespace(get_client=AsyncMock(return_value=client))

        for bad_path in ("../../../../agents/other", "%2e%2e/%2e%2e/x"):
            bad_response = await http_json_proxy(
                request=_a2a_request(method="POST"),
                agent_path="test-agent",
                http_json_path=bad_path,
                user_context=_AUTH_CONTEXT,
                a2a_agent_service=a2a_agent_service,
                acl_service=acl_service,
                a2a_client_registry=registry,
            )
            assert bad_response.status_code == 400
            assert recorded == []

        ok_response = await http_json_proxy(
            request=_a2a_request(method="POST"),
            agent_path="test-agent",
            http_json_path="v1/message:send",
            user_context=_AUTH_CONTEXT,
            a2a_agent_service=a2a_agent_service,
            acl_service=acl_service,
            a2a_client_registry=registry,
        )

    assert ok_response.status_code == 200
    assert len(recorded) == 1
    expected_raw_path = a2a_http.URL(base_url).raw_path.rstrip(b"/") + b"/v1/message:send"
    assert recorded[0].url.raw_path == expected_raw_path


def test_httpx2_decoders_supported_decoders_is_accessible():
    """
    Canary for the private-API coupling in `_HTTPX_DECODABLE_CONTENT_ENCODINGS`
    (registry/src/registry/api/proxy_routes.py).

    That constant is derived from `httpx2._decoders.SUPPORTED_DECODERS`, an underscore-prefixed
    module that is not part of httpx2's public API and could be renamed, restructured, or removed
    in a future httpx2 version without a deprecation warning. If that ever happens, we want it
    caught here as a fast, obvious CI failure -- not later as a mystifying prod bug where the
    proxy silently mis-forwards still-compressed bytes because the derived set quietly went empty
    or the import broke in some less direct way.
    """
    import httpx2

    assert frozenset(httpx2._decoders.SUPPORTED_DECODERS.keys())


def _proxy_receive():
    async def receive() -> dict:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    return receive


def _proxy_post_request(extra_headers: list[tuple[bytes, bytes]]) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": f"/proxy/server/{VALID_OBJECT_ID}/github",
        "query_string": b"",
        "headers": [(b"accept", b"text/event-stream"), *extra_headers],
        "path_params": {"user_id": VALID_OBJECT_ID, "server_path": "github"},
    }
    return Request(scope, receive=_proxy_receive())


async def _run_proxy_and_capture(monkeypatch, msg_body: dict, extra_headers=None):
    """Drive dynamic_mcp_post_proxy through a real (mocked) downstream call.

    Returns (captured_downstream_headers, exported_spans).
    """

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(proxy_routes, "_TRACER", provider.get_tracer("test"))

    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value=msg_body),
    )

    # build_authenticated_headers passes the accumulated headers straight through, so the
    # injection step is what must strip any client-supplied trace headers.
    async def fake_build(**kwargs):
        return dict(kwargs["additional_headers"])

    monkeypatch.setattr(proxy_routes, "build_authenticated_headers", AsyncMock(side_effect=fake_build))

    captured: dict = {}

    class _FakeStreamCtx:
        async def __aenter__(self):
            return SimpleNamespace(
                headers=httpx2.Headers({"content-type": "application/json"}),
                status_code=200,
                aread=AsyncMock(return_value=b'{"jsonrpc":"2.0","id":1,"result":{}}'),
            )

        async def __aexit__(self, *args):
            return False

    def fake_stream(method, url, headers=None, content=None):
        captured["headers"] = headers
        return _FakeStreamCtx()

    proxy_client = Mock()
    proxy_client.stream = fake_stream

    resp = await dynamic_mcp_post_proxy(
        request=_proxy_post_request(extra_headers or []),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled=True)),
        oauth_service=Mock(),
        proxy_client=proxy_client,
        acl_service=_acl_service(),
        consent_store=_consent_store(has_server_consent=True),
    )
    assert resp.status_code == 200
    return captured["headers"], exporter.get_finished_spans()


async def test_proxy_creates_span_and_injects_fresh_trace_context(monkeypatch):
    headers, spans = await _run_proxy_and_capture(
        monkeypatch, {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "search"}, "id": 1}
    )

    assert any(s.name == "proxy.dynamic_mcp_post_proxy" for s in spans)
    assert "traceparent" in headers
    # W3C baggage percent-encodes reserved chars, so "tools/call" → "tools%2Fcall".
    assert "jarvis.mcp.method=tools%2Fcall" in headers["baggage"]
    assert "jarvis.mcp.tool_name=search" in headers["baggage"]


async def test_proxy_strips_client_supplied_trace_headers(monkeypatch):
    attacker = [
        (b"traceparent", b"00-11111111111111111111111111111111-2222222222222222-01"),
        (b"tracestate", b"attacker=1"),
        (b"baggage", b"attacker=pwned"),
    ]
    headers, _ = await _run_proxy_and_capture(
        monkeypatch,
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "search"}, "id": 1},
        extra_headers=attacker,
    )

    assert headers.get("traceparent") != "00-11111111111111111111111111111111-2222222222222222-01"
    assert "attacker" not in headers.get("baggage", "")
    assert "tracestate" not in headers


async def test_proxy_tool_name_baggage_only_for_tools_call(monkeypatch):
    headers, _ = await _run_proxy_and_capture(monkeypatch, {"jsonrpc": "2.0", "method": "initialize", "id": 1})

    assert "jarvis.mcp.method=initialize" in headers["baggage"]
    assert "jarvis.mcp.tool_name" not in headers["baggage"]


async def test_proxy_truncates_overlong_tool_name(monkeypatch):
    from registry_pkgs.telemetry.trace_propagation import MAX_BAGGAGE_VALUE_LENGTH

    long_name = "a" * (MAX_BAGGAGE_VALUE_LENGTH + 100)
    headers, _ = await _run_proxy_and_capture(
        monkeypatch,
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": long_name}, "id": 1},
    )

    injected = headers["baggage"]
    assert "jarvis.mcp.tool_name=" + "a" * MAX_BAGGAGE_VALUE_LENGTH in injected
    assert "a" * (MAX_BAGGAGE_VALUE_LENGTH + 1) not in injected


async def test_proxy_truncates_overlong_mcp_method(monkeypatch):
    from registry_pkgs.telemetry.trace_propagation import MAX_BAGGAGE_VALUE_LENGTH

    long_method = "m" * (MAX_BAGGAGE_VALUE_LENGTH + 100)
    headers, _ = await _run_proxy_and_capture(monkeypatch, {"jsonrpc": "2.0", "method": long_method, "id": 1})

    injected = headers["baggage"]
    assert "jarvis.mcp.method=" + "m" * MAX_BAGGAGE_VALUE_LENGTH in injected
    assert "m" * (MAX_BAGGAGE_VALUE_LENGTH + 1) not in injected


# --- Trace-context propagation on the GET/SSE MCP proxy and the A2A passthrough (AS-1847 follow-up) ---


def _tracer_with_exporter(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from registry.api import proxy_routes

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(proxy_routes, "_TRACER", provider.get_tracer("test"))
    return exporter


_ATTACKER_TRACE_HEADERS = [
    (b"traceparent", b"00-11111111111111111111111111111111-2222222222222222-01"),
    (b"tracestate", b"attacker=1"),
    (b"baggage", b"attacker=pwned"),
]


async def _run_get_proxy_and_capture(
    monkeypatch, request_headers: list[tuple[bytes, bytes]]
) -> tuple[Response, dict[str, str]]:
    """Drive dynamic_mcp_get_proxy against a recording SSE stream; return (response, downstream headers)."""
    monkeypatch.setattr(
        proxy_routes, "build_authenticated_headers", AsyncMock(side_effect=lambda **kw: dict(kw["additional_headers"]))
    )

    captured: dict[str, Any] = {}

    class _Ctx:
        async def __aenter__(self):
            return SimpleNamespace(
                headers=httpx2.Headers({"content-type": "text/event-stream"}),
                status_code=200,
                aiter_bytes=lambda: iter(()),
            )

        async def __aexit__(self, *args):
            return False

    def fake_stream(method, url, headers=None, content=None, timeout=None):
        captured["headers"] = headers
        return _Ctx()

    proxy_client = Mock()
    proxy_client.stream = fake_stream

    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": f"/proxy/server/{VALID_OBJECT_ID}/github",
        "query_string": b"",
        "headers": request_headers,
        "path_params": {"user_id": VALID_OBJECT_ID, "server_path": "github"},
    }
    resp = await dynamic_mcp_get_proxy(
        request=Request(scope, receive=_proxy_receive()),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=_server_service(_make_server(enabled=True)),
        oauth_service=Mock(),
        proxy_client=proxy_client,
        acl_service=_acl_service(),
    )
    return resp, captured["headers"]


async def _run_a2a_and_capture(request_headers: list[tuple[bytes, bytes]]) -> tuple[Response, dict[str, str]]:
    """Drive _forward_a2a against a recording JSON response; return (response, downstream headers)."""
    captured: dict[str, Any] = {}

    class _Ctx:
        async def __aenter__(self):
            return SimpleNamespace(
                headers=a2a_http.Headers({"content-type": "application/json"}),
                status_code=200,
                aread=AsyncMock(return_value=b"{}"),
            )

        async def __aexit__(self, *args):
            return False

    def fake_stream(method, url, headers=None, content=None, params=None, timeout=None):
        captured["headers"] = headers
        return _Ctx()

    proxy_client = Mock()
    proxy_client.stream = fake_stream

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/proxy/a2a/test-agent",
        "query_string": b"",
        "headers": request_headers,
        "path_params": {"agent_path": "test-agent"},
    }
    resp = await proxy_routes._forward_a2a(
        Request(scope, receive=_proxy_receive()),
        "https://agent.example.com/a2a",
        proxy_client,
        "test-agent",
    )
    return resp, captured["headers"]


async def test_get_proxy_strips_client_trace_headers_and_creates_span(monkeypatch):
    exporter = _tracer_with_exporter(monkeypatch)

    resp, headers = await _run_get_proxy_and_capture(
        monkeypatch, [(b"accept", b"text/event-stream"), *_ATTACKER_TRACE_HEADERS]
    )

    assert resp.status_code == 200
    assert "traceparent" in headers
    assert headers.get("traceparent") != "00-11111111111111111111111111111111-2222222222222222-01"
    assert "attacker" not in headers.get("baggage", "")
    assert "tracestate" not in headers
    assert any(s.name == "proxy.dynamic_mcp_get_proxy" for s in exporter.get_finished_spans())


async def test_forward_a2a_strips_client_trace_headers_and_creates_span(monkeypatch):
    exporter = _tracer_with_exporter(monkeypatch)

    resp, headers = await _run_a2a_and_capture([(b"authorization", b"Bearer caller-token"), *_ATTACKER_TRACE_HEADERS])

    assert resp.status_code == 200
    assert "traceparent" in headers
    assert headers.get("traceparent") != "00-11111111111111111111111111111111-2222222222222222-01"
    assert "attacker" not in headers.get("baggage", "")
    assert "tracestate" not in headers
    assert any(s.name == "proxy.forward_a2a" for s in exporter.get_finished_spans())


# --- Downstream 401 recovery on the proxy routes (AS-1929) ---

_DOWNSTREAM_CHALLENGE = (
    'Bearer resource_metadata="https://mcp.atlassian.com/.well-known/oauth-protected-resource/v2/mcp"'
)

_SSE_EVENT = b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'


class _FakeDownstream:
    """proxy_client.stream stand-in that answers each send with the next queued (status, headers).

    The body is buffered JSON, or an event stream when ``sse`` is set whose chunks come from
    ``body`` (a callable returning a fresh async iterator). ``stream_error`` makes the send fail,
    and ``content_type`` overrides the ``Content-Type`` of the answer.
    """

    def __init__(
        self,
        *statuses: int,
        sse: bool = False,
        body: Callable[[], AsyncIterator[bytes]] | None = None,
        stream_error: Exception | None = None,
        content_type: str | None = None,
    ) -> None:
        self.statuses = list(statuses)
        self.sse = sse
        self.body = body
        self.stream_error = stream_error
        self.content_type = content_type
        self.sent_headers: list[dict[str, str]] = []
        self.closed = 0

    def stream(self, method, url, headers=None, content=None, timeout=None):
        self.sent_headers.append(dict(headers or {}))
        if self.stream_error is not None:
            raise self.stream_error
        status = self.statuses.pop(0)
        downstream = self
        response_headers = {
            "content-type": self.content_type or ("text/event-stream" if self.sse else "application/json")
        }
        if status == 401:
            response_headers["www-authenticate"] = _DOWNSTREAM_CHALLENGE

        async def default_body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT

        class _Ctx:
            async def __aenter__(self):
                return SimpleNamespace(
                    headers=httpx2.Headers(response_headers),
                    status_code=status,
                    aread=AsyncMock(return_value=b'{"jsonrpc":"2.0","id":1,"result":{}}'),
                    aiter_bytes=downstream.body or default_body,
                )

            async def __aexit__(self, *args):
                downstream.closed += 1
                return False

        return _Ctx()


def _token_header_builder(monkeypatch, tokens: list[str]) -> None:
    async def build(**kwargs):
        if not tokens:
            raise UrlElicitationRequiredException("login", auth_url="https://login.example", server_name="github")
        return {**kwargs["additional_headers"], "Authorization": f"Bearer {tokens[0]}"}

    monkeypatch.setattr(proxy_routes, "build_authenticated_headers", AsyncMock(side_effect=build))


def _recorder() -> proxy_routes._ProxyRequestMetrics:
    """A metrics recorder for code that is called directly instead of through a handler."""
    return proxy_routes._ProxyRequestMetrics(server_name="github", http_method="POST", mcp_method="tools/call")


async def _proxy(downstream, server, oauth_service, method: str = "tools/call"):
    return await proxy_routes.proxy_to_mcp_server(
        call=ProxyCall.from_message(1, method, {}, b"{}", None),
        request=_proxy_post_request([]),
        target_url="https://mcp.atlassian.com/v2/mcp",
        auth_context=_AUTH_CONTEXT,
        server=server,
        oauth_service=oauth_service,
        proxy_client=downstream,
        metrics=_recorder(),
    )


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
async def test_post_proxy_401_refresh_resends_once(monkeypatch, method):
    tokens = ["t1"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()

    async def refreshed(*args, **kwargs):
        tokens[0] = "t2"
        return "t2"

    oauth_service.recover_from_unauthorized = AsyncMock(side_effect=refreshed)
    sent: list[httpx2.Request] = []

    def downstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx2.Response(
                401, headers={"WWW-Authenticate": _DOWNSTREAM_CHALLENGE, "Set-Cookie": "retry=1; Path=/"}
            )
        return httpx2.Response(200, json={"result": {}})

    async with per_call_httpx2_client(httpx2.MockTransport(downstream)) as client:
        resp = await _proxy(client, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service, method)

    assert resp.status_code == 200
    assert "www-authenticate" not in {k.lower() for k in resp.headers}
    assert [req.headers["Authorization"] for req in sent] == ["Bearer t1", "Bearer t2"]
    assert [req.headers.get("cookie") for req in sent] == [None, "retry=1"]
    assert oauth_service.recover_from_unauthorized.await_args.kwargs == {
        "rejected_access_token": "t1",
        "www_authenticate": _DOWNSTREAM_CHALLENGE,
        "is_retry": False,
    }


@pytest.mark.parametrize("method", ["initialize", "tools/call"])
async def test_post_proxy_401_failed_refresh_returns_registry_challenge_or_elicitation(monkeypatch, method):
    tokens = ["t1"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()

    async def failed(*args, **kwargs):
        tokens.clear()
        return None

    oauth_service.recover_from_unauthorized = AsyncMock(side_effect=failed)
    downstream = _FakeDownstream(401)

    resp = await _proxy(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service, method)

    if method == "initialize":
        assert resp.status_code == 401
        challenge = resp.headers["www-authenticate"]
        assert settings.jarvis_realm in challenge
        assert "mcp.atlassian.com" not in challenge
    else:
        assert resp.status_code == 200
        body = json.loads(resp.body)
        assert body["error"]["data"]["elicitations"][0]["url"] == "https://login.example"
        assert "www-authenticate" not in {k.lower() for k in resp.headers}
    assert len(downstream.sent_headers) == 1


@pytest.mark.parametrize("method", ["initialize", "tools/call"])
async def test_post_proxy_second_401_loop_guard(monkeypatch, method):
    tokens = ["t1"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()
    message = "github rejected a freshly issued access token; the server's OAuth configuration may be incompatible"

    async def recover(*args, is_retry, **kwargs):
        if is_retry:
            raise DownstreamAuthRejectedException(message)
        tokens[0] = "t2"
        return "t2"

    oauth_service.recover_from_unauthorized = AsyncMock(side_effect=recover)
    downstream = _FakeDownstream(401, 401)

    resp = await _proxy(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service, method)

    assert resp.status_code == 200
    body = json.loads(resp.body)
    # tools/call carries the refusal as an isError result; handshake methods must get a JSON-RPC error.
    if method == "tools/call":
        assert body["result"]["isError"] is True
    else:
        assert "result" not in body
        assert body["error"]["code"] == -32003
    assert message in json.dumps(body)
    assert len(downstream.sent_headers) == 2


async def test_post_proxy_second_401_changed_discovery_returns_login(monkeypatch):
    tokens = ["t1"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()

    async def recover(*args, is_retry, **kwargs):
        if is_retry:
            tokens.clear()  # changed discovery: Registry tokens deleted
            return None
        tokens[0] = "t2"
        return "t2"

    oauth_service.recover_from_unauthorized = AsyncMock(side_effect=recover)
    downstream = _FakeDownstream(401, 401)

    resp = await _proxy(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service, "initialize")

    assert resp.status_code == 401
    assert settings.jarvis_realm in resp.headers["www-authenticate"]


@pytest.mark.parametrize("method", ["initialize", "tools/call"])
async def test_post_proxy_no_third_send(monkeypatch, method):
    tokens = ["t1"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()

    async def other_pod(*args, is_retry, **kwargs):
        tokens[0] = "t-login" if is_retry else "t2"
        return None

    oauth_service.recover_from_unauthorized = AsyncMock(side_effect=other_pod)
    downstream = _FakeDownstream(401, 401, 200)

    resp = await _proxy(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service, method)

    assert len(downstream.sent_headers) == 2
    body = json.loads(resp.body)
    if method == "tools/call":
        assert body["result"]["isError"] is True
    else:
        assert "result" not in body
        assert body["error"]["code"] == -32003
    assert "Authorization for github changed during this call; retry it." in json.dumps(body)


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
async def test_forward_without_event_stream_accept_rejects_by_method(method):
    """A client that can't accept text/event-stream is refused before any downstream send; handshake
    methods get a JSON-RPC Invalid Request error, tools/call an isError result."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("testserver", 80),
            "path": f"/proxy/server/{VALID_OBJECT_ID}/github",
            "query_string": b"",
            "headers": [(b"accept", b"application/json")],
        },
        receive=_proxy_receive(),
    )
    downstream = _FakeDownstream()

    resp = await proxy_routes._forward_to_downstream(
        call=ProxyCall.from_message(1, method, {}, b"{}", None),
        request=request,
        target_url="https://example.com/mcp",
        proxy_client=downstream,
        headers={},
        metrics=_recorder(),
    )

    body = json.loads(resp.body)
    assert resp.status_code == 200
    assert downstream.sent_headers == []
    if method == "tools/call":
        assert body["result"]["isError"] is True
        assert "text/event-stream" in body["result"]["content"][0]["text"]
    else:
        assert "result" not in body
        assert body["error"]["code"] == -32600
        assert "text/event-stream" in body["error"]["message"]


async def test_post_proxy_non_oauth_401_is_relayed(monkeypatch):
    tokens = ["api-key"]
    _token_header_builder(monkeypatch, tokens)
    oauth_service = Mock()
    oauth_service.recover_from_unauthorized = AsyncMock()
    downstream = _FakeDownstream(401)

    resp = await _proxy(downstream, _make_server(), oauth_service)

    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == _DOWNSTREAM_CHALLENGE
    oauth_service.recover_from_unauthorized.assert_not_awaited()


async def _get(downstream, server, oauth_service, *, acl=None, server_service=None, sse_accept=True):
    return await dynamic_mcp_get_proxy(
        request=Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "server": ("testserver", 80),
                "path": f"/proxy/server/{VALID_OBJECT_ID}/github",
                "query_string": b"",
                "headers": [(b"accept", b"text/event-stream" if sse_accept else b"application/json")],
                "path_params": {"user_id": VALID_OBJECT_ID, "server_path": "github"},
            },
            receive=_proxy_receive(),
        ),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=server_service if server_service is not None else _server_service(server),
        oauth_service=oauth_service,
        proxy_client=downstream,
        acl_service=acl if acl is not None else _acl_service(),
    )


async def test_get_proxy_oauth_401_deletes_rejected_token_and_returns_problem(monkeypatch):
    _token_header_builder(monkeypatch, ["t1"])
    oauth_service = Mock()
    oauth_service.token_service.delete_access_token_if_matches = AsyncMock(return_value=True)
    downstream = _FakeDownstream(401)

    resp = await _get(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service)

    assert resp.status_code == 401
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert settings.jarvis_realm in resp.headers["www-authenticate"]
    assert "mcp.atlassian.com" not in resp.headers["www-authenticate"]
    oauth_service.token_service.delete_access_token_if_matches.assert_awaited_once_with(VALID_OBJECT_ID, "github", "t1")
    assert downstream.closed == 1


async def test_get_proxy_non_oauth_401_is_relayed(monkeypatch):
    _token_header_builder(monkeypatch, ["api-key"])
    oauth_service = Mock()
    oauth_service.token_service.delete_access_token_if_matches = AsyncMock()
    downstream = _FakeDownstream(401)

    resp = await _get(downstream, _make_server(), oauth_service)

    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == _DOWNSTREAM_CHALLENGE
    oauth_service.token_service.delete_access_token_if_matches.assert_not_awaited()


_MODERN = "2026-07-28"
_CONSENT_KEY = UrlElicitationInputKey.CONSENT
_OAUTH_KEY = UrlElicitationInputKey.AUTHORIZATION
_CAP_KEY = "io.modelcontextprotocol/clientCapabilities"


def _direct_message(
    method: str = "tools/call",
    *,
    action: Literal["accept", "decline", "cancel"] | None = None,
    capable: bool = True,
    key: UrlElicitationInputKey = _CONSENT_KEY,
) -> dict[str, Any]:
    params = {"name": "search", "_meta": {_CAP_KEY: {"elicitation": {"url": {}}} if capable else {}}}
    if action is not None:
        params["inputResponses"] = {key: {"action": action}}
    return {"jsonrpc": "2.0", "id": "中文-id", "method": method, "params": params}


def _direct_request(message: dict[str, Any], version: str | None = _MODERN, raw: bytes | None = None) -> Request:
    body = raw if raw is not None else json.dumps(message, ensure_ascii=False).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    request = _proxy_post_request([])
    request.scope["headers"].extend([(b"content-length", str(len(body)).encode())])
    if version is not None:
        request.scope["headers"].append((b"mcp-protocol-version", version.encode()))
    return Request(request.scope, receive=receive)


async def _direct_run(
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
    *,
    consent: bool = False,
    version: str | None = _MODERN,
    raw: bytes | None = None,
    reauth: bool = False,
    statuses: tuple[int, ...] = (200,),
    server: SimpleNamespace | None = None,
    store: Mock | None = None,
    pending: Mock | None = None,
    acl: Mock | None = None,
) -> tuple[Response, list[httpx2.Request], AsyncMock, Mock, Mock]:
    requests = []
    statuses = iter(statuses)

    def downstream(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(next(statuses), json={"jsonrpc": "2.0", "id": message.get("id"), "result": {}})

    async def build(**kwargs: Any) -> dict[str, str]:
        if reauth:
            raise UrlElicitationRequiredException("login", auth_url="https://login.example/auth", server_name="github")
        return {**kwargs["additional_headers"], "Authorization": "Bearer downstream", "Content-Length": "9999"}

    builder = AsyncMock(side_effect=build)
    monkeypatch.setattr(proxy_routes, "build_authenticated_headers", builder)
    store = store if store is not None else _consent_store(has_server_consent=consent)
    pending = pending if pending is not None else Mock(spec=PendingConsentStore)
    oauth = Mock(recover_from_unauthorized=AsyncMock())
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(downstream)) as client:
        response = await dynamic_mcp_post_proxy(
            request=_direct_request(message, version, raw),
            user_id=VALID_OBJECT_ID,
            server_path="github",
            auth_context=_AUTH_CONTEXT,
            server_service=_server_service(server or _make_server()),
            oauth_service=oauth,
            proxy_client=client,
            acl_service=acl or _acl_service(),
            consent_store=store,
            pending_store=pending,
        )
    return response, requests, builder, store, pending


@pytest.mark.parametrize("method", ["tools/call", "prompts/get", "resources/read"])
@pytest.mark.parametrize("reauth", [False, True])
async def test_direct_modern_input_required_wire(monkeypatch: pytest.MonkeyPatch, method: str, reauth: bool) -> None:
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(method), consent=reauth, reauth=reauth)
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["id"] == "中文-id"
    result = body["result"]
    assert result["resultType"] == "input_required"
    assert "requestState" not in result
    key = _OAUTH_KEY if reauth else _CONSENT_KEY
    assert set(result["inputRequests"]) == {key}
    prompt = result["inputRequests"][key]
    assert prompt["method"] == "elicitation/create"
    assert prompt["params"]["mode"] == "url"
    assert "elicitationId" not in prompt["params"]
    assert ("login.example" if reauth else "/consent/server?nonce=") in prompt["params"]["url"]
    assert not requests


@pytest.mark.parametrize(
    "method",
    ["initialize", "server/discover", "tools/list", "resources/list", "resources/templates/list", "prompts/list"],
)
async def test_direct_list_and_discover_consent_exemption(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    response, requests, _, store, pending = await _direct_run(monkeypatch, _direct_message(method))
    assert response.status_code == 200
    assert len(requests) == 1
    store.has_server_consent.assert_not_awaited()
    pending.save.assert_not_awaited()


@pytest.mark.parametrize(
    "method",
    ["initialize", "server/discover", "tools/list", "resources/list", "resources/templates/list", "prompts/list"],
)
async def test_direct_reauth_method_classification(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(method), reauth=True)
    if method in {"initialize", "server/discover", "tools/list"}:
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]
    else:
        assert response.status_code == 200
        error = json.loads(response.body)["error"]
        assert error["code"] == -32003
        assert "https://login.example/auth" in error["message"]
    assert not requests


@pytest.mark.parametrize("method,capable", [("tools/call", False), ("completion/complete", True)])
async def test_direct_modern_text_fallback(monkeypatch: pytest.MonkeyPatch, method: str, capable: bool) -> None:
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(method, capable=capable))
    body = json.loads(response.body)
    if method == "tools/call":
        assert body["result"]["resultType"] == "complete"
        assert body["result"]["isError"] is True
    else:
        assert body["error"]["code"] == -32003
    assert "/consent/server?nonce=" in response.body.decode()
    assert not requests


@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
@pytest.mark.parametrize("consent", [False, True])
async def test_direct_retry_terminal_and_cancel_before_execution(
    monkeypatch: pytest.MonkeyPatch, action: Literal["accept", "decline", "cancel"] | None, consent: bool
) -> None:
    response, requests, builder, store, pending = await _direct_run(
        monkeypatch, _direct_message(action=action), consent=consent
    )
    if action == "accept" and consent:
        assert len(requests) == 1
        assert "inputResponses" not in json.loads(requests[0].content)["params"]
        return
    body = json.loads(response.body)
    assert body["result"]["resultType"] == "complete"
    assert body["result"]["isError"] is True
    assert not requests
    if action != "accept":
        assert "declined or cancelled" in body["result"]["content"][0]["text"]
        store.has_server_consent.assert_not_awaited()
        builder.assert_not_awaited()
        pending.save.assert_not_awaited()


async def test_direct_consent_then_oauth_prompts_under_authorization_key(monkeypatch: pytest.MonkeyPatch) -> None:
    response, requests, _, _, _ = await _direct_run(
        monkeypatch, _direct_message(action="accept"), consent=True, reauth=True
    )
    result = json.loads(response.body)["result"]
    assert result["resultType"] == "input_required"
    assert set(result["inputRequests"]) == {_OAUTH_KEY}
    assert result["inputRequests"][_OAUTH_KEY]["params"]["url"] == "https://login.example/auth"
    assert not requests


async def test_direct_oauth_retry_still_failing_returns_text(monkeypatch: pytest.MonkeyPatch) -> None:
    response, requests, _, _, _ = await _direct_run(
        monkeypatch, _direct_message(action="accept", key=_OAUTH_KEY), consent=True, reauth=True
    )
    result = json.loads(response.body)["result"]
    assert result["resultType"] == "complete"
    assert "https://login.example/auth" in result["content"][0]["text"]
    assert not requests


@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_direct_oauth_decline_stops_before_consent(
    monkeypatch: pytest.MonkeyPatch, action: Literal["decline", "cancel"]
) -> None:
    response, requests, builder, store, _ = await _direct_run(
        monkeypatch, _direct_message(action=action, key=_OAUTH_KEY), consent=True, reauth=True
    )
    result = json.loads(response.body)["result"]
    assert "declined or cancelled" in result["content"][0]["text"]
    store.has_server_consent.assert_not_awaited()
    builder.assert_not_awaited()
    assert not requests


@pytest.mark.parametrize("version", [None, "2025-11-25", "unknown", ""])
async def test_direct_legacy_and_unknown_authorization(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(), version=version)
    error = json.loads(response.body)["error"]
    assert error["code"] == (-32042 if version in {None, "2025-11-25"} else -32003)
    if error["code"] == -32042:
        assert set(error["data"]["elicitations"][0]) == {"mode", "message", "url", "elicitationId"}
        UUID(error["data"]["elicitations"][0]["elicitationId"])
    assert not requests


@pytest.mark.parametrize(
    "params",
    [
        None,
        [],
        {"_meta": None},
        {"_meta": {_CAP_KEY: []}},
        {"inputResponses": []},
        {"inputResponses": {_CONSENT_KEY: None}},
        {"inputResponses": {_CONSENT_KEY: {}}},
        {"inputResponses": {_CONSENT_KEY: {"action": "invalid"}}},
        {"inputResponses": {_OAUTH_KEY: {"action": "invalid"}}},
    ],
)
async def test_direct_invalid_consumed_fields_are_protocol_errors(monkeypatch: pytest.MonkeyPatch, params: Any) -> None:
    message = _direct_message()
    message["params"] = params
    response, requests, builder, store, pending = await _direct_run(monkeypatch, message)
    assert json.loads(response.body)["error"]["code"] == -32602
    builder.assert_not_awaited()
    store.has_server_consent.assert_not_awaited()
    assert not requests
    pending.save.assert_not_awaited()


@pytest.mark.parametrize(
    "version,answer", [(_MODERN, "accept"), (_MODERN, None), ("unknown", "accept"), ("2025-11-25", "accept")]
)
async def test_direct_preserves_downstream_fields_and_byte_lengths(
    monkeypatch: pytest.MonkeyPatch, version: str | None, answer: Literal["accept", "decline", "cancel"] | None
) -> None:
    message = _direct_message(action=answer)
    message["extra"] = {"未知": True}
    message["params"]["inputResponses"] = {
        **message["params"].get("inputResponses", {}),
        "downstream": {"action": "accept", "custom": [1, 2]},
    }
    message["params"]["requestState"] = "opaque下游state"
    raw = ("  " + json.dumps(message, ensure_ascii=False, indent=2) + "\n").encode()
    response, requests, _, _, _ = await _direct_run(monkeypatch, message, consent=True, version=version, raw=raw)
    assert response.status_code == 200
    sent = requests[0]
    assert int(sent.headers["content-length"]) == len(sent.content)
    expected = json.loads(raw)
    if version == _MODERN and answer == "accept":
        del expected["params"]["inputResponses"][_CONSENT_KEY]
        assert json.loads(sent.content) == expected
    else:
        assert sent.content == raw
    assert sent.headers["mcp-protocol-version"] == version


_REGISTRY_KEY_SETS = pytest.mark.parametrize(
    "keys",
    [(_CONSENT_KEY,), (_OAUTH_KEY,), (_CONSENT_KEY, _OAUTH_KEY)],
    ids=["consent", "authorization", "both"],
)


def _accepted_retry(keys: tuple[UrlElicitationInputKey, ...]) -> dict[str, Any]:
    message = _direct_message()
    message["params"]["inputResponses"] = {key: {"action": "accept"} for key in keys}
    return message


@_REGISTRY_KEY_SETS
async def test_direct_strips_every_registry_key(
    monkeypatch: pytest.MonkeyPatch, keys: tuple[UrlElicitationInputKey, ...]
) -> None:
    message = _accepted_retry(keys)
    message["params"]["inputResponses"]["downstream"] = {"action": "accept", "custom": [1, 2]}
    message["params"]["requestState"] = "opaque下游state"
    response, requests, _, _, _ = await _direct_run(monkeypatch, message, consent=True)
    assert response.status_code == 200
    (sent,) = requests
    expected = json.loads(json.dumps(message))
    expected["params"]["inputResponses"] = {"downstream": {"action": "accept", "custom": [1, 2]}}
    assert json.loads(sent.content) == expected
    assert int(sent.headers["content-length"]) == len(sent.content)


@_REGISTRY_KEY_SETS
async def test_direct_strip_drops_empty_input_responses(
    monkeypatch: pytest.MonkeyPatch, keys: tuple[UrlElicitationInputKey, ...]
) -> None:
    _, requests, _, _, _ = await _direct_run(monkeypatch, _accepted_retry(keys), consent=True)
    (sent,) = requests
    assert "inputResponses" not in json.loads(sent.content)["params"]
    assert int(sent.headers["content-length"]) == len(sent.content)


@_REGISTRY_KEY_SETS
async def test_direct_oauth_resend_reuses_clean_body_and_computed_length(
    monkeypatch: pytest.MonkeyPatch, keys: tuple[UrlElicitationInputKey, ...]
) -> None:
    message = _accepted_retry(keys)
    _, requests, builder, _, _ = await _direct_run(
        monkeypatch, message, consent=True, statuses=(401, 200), server=_make_server(auth_mode=McpAuthMode.OAUTH)
    )
    assert len(requests) == 2
    assert requests[0].content == requests[1].content
    assert "inputResponses" not in json.loads(requests[1].content)["params"]
    assert all(int(r.headers["content-length"]) == len(r.content) for r in requests)
    assert builder.await_count == 2


@pytest.mark.parametrize("operation", ["check", "save"])
async def test_direct_redis_failure_is_internal_error(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    from redis.exceptions import RedisError

    store = _consent_store(has_server_consent=False)
    pending = Mock(spec=PendingConsentStore)
    if operation == "check":
        store.has_server_consent.side_effect = RedisError("private data")
    else:
        pending.save.side_effect = RedisError("private data")
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(), store=store, pending=pending)
    assert json.loads(response.body)["error"] == {"code": -32603, "message": "Internal server error"}
    assert not requests


@pytest.mark.parametrize("operation", ["check", "save"])
async def test_direct_consent_io_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_release(*args: Any) -> bool:
        entered.set()
        await release.wait()
        return False

    store = _consent_store(has_server_consent=False)
    pending = Mock(spec=PendingConsentStore)
    if operation == "check":
        store.has_server_consent.side_effect = wait_for_release
    else:
        pending.save.side_effect = wait_for_release
    task = asyncio.create_task(_direct_run(monkeypatch, _direct_message(), store=store, pending=pending))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not task.done()
    finally:
        release.set()
        await task


@pytest.mark.parametrize("capabilities", [None, {"elicitation": {"form": {}}}])
async def test_direct_missing_or_form_only_capabilities_use_text(
    monkeypatch: pytest.MonkeyPatch, capabilities: dict[str, Any] | None
) -> None:
    message = _direct_message()
    if capabilities is None:
        del message["params"]["_meta"][_CAP_KEY]
    else:
        message["params"]["_meta"][_CAP_KEY] = capabilities
    response, _, _, _, _ = await _direct_run(monkeypatch, message)
    assert json.loads(response.body)["result"]["resultType"] == "complete"


async def test_direct_other_downstream_answer_is_not_registry_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _direct_message()
    message["params"]["inputResponses"] = {"downstream": {"action": "accept"}}
    response, _, _, _, _ = await _direct_run(monkeypatch, message)
    assert json.loads(response.body)["result"]["resultType"] == "input_required"


@pytest.mark.parametrize("method", ["prompts/get", "resources/read", "completion/complete"])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_direct_non_tool_retry_uses_jsonrpc_error(
    monkeypatch: pytest.MonkeyPatch, method: str, action: Literal["accept", "decline", "cancel"] | None
) -> None:
    response, requests, _, _, _ = await _direct_run(monkeypatch, _direct_message(method, action=action))
    assert json.loads(response.body)["error"]["code"] == -32003
    assert not requests


@pytest.mark.parametrize("method", ["server/discover", "resources/list", "tools/call"])
async def test_direct_consent_exempt_and_accept_still_enforce_acl(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    response, requests, builder, store, _ = await _direct_run(
        monkeypatch, _direct_message(method, action="accept"), consent=True, acl=_acl_service(denied=True)
    )
    assert "Access denied" in response.body.decode()
    assert not requests
    builder.assert_not_awaited()
    store.has_server_consent.assert_not_awaited()


@pytest.mark.parametrize("server", [_make_server(enabled=False), _make_server(transport="stdio")])
async def test_direct_accept_does_not_bypass_server_configuration(
    monkeypatch: pytest.MonkeyPatch, server: SimpleNamespace | None
) -> None:
    response, requests, builder, _, _ = await _direct_run(
        monkeypatch, _direct_message(action="accept"), consent=True, server=server
    )
    assert json.loads(response.body)["result"]["isError"] is True
    assert not requests
    builder.assert_not_awaited()


async def test_direct_legacy_reauth_preserves_url_elicitation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = "c7ce6a46-0147-4021-abaa-6d2a54f8357c"
    parse = Mock(return_value=expected)
    monkeypatch.setattr(proxy_routes, "parse_elicitation_id", parse)
    response, _, _, _, _ = await _direct_run(
        monkeypatch, _direct_message(), consent=True, reauth=True, version="2025-11-25"
    )
    assert json.loads(response.body)["error"]["data"]["elicitations"][0]["elicitationId"] == expected
    parse.assert_called_once_with("https://login.example/auth")


async def test_mcp_preserves_explicit_server_cookie() -> None:
    server = _make_server()
    server.config["headers"] = {"Cookie": "configured=1"}
    downstream = Mock(return_value=httpx2.Response(200, json={"result": {}}))
    async with per_call_httpx2_client(httpx2.MockTransport(downstream)) as client:
        response = await _proxy(client, server, Mock())
    assert response.status_code == 200
    assert downstream.call_args.args[0].headers["cookie"] == "configured=1"


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_mcp_refused_redirect_returns_proxy_error(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    _token_header_builder(monkeypatch, ["token"])
    target = "https://other.example/path"
    downstream = Mock(return_value=httpx2.Response(307, headers={"Location": target}))
    async with per_call_httpx2_client(httpx2.MockTransport(downstream)) as client:
        if method == "GET":
            response = await _get(client, _make_server(), Mock())
            assert response.status_code == 500
        else:
            response = await _proxy(client, _make_server(), Mock())
            assert response.status_code == 200
            assert json.loads(response.body)["error"] == {"code": -32603, "message": "gateway internal error"}
    downstream.assert_called_once()
    assert "location" not in response.headers


@pytest.mark.parametrize("is_jsonrpc", [True, False])
async def test_a2a_refused_redirect_returns_proxy_error(is_jsonrpc: bool) -> None:
    downstream = Mock(return_value=a2a_http.Response(307, headers={"Location": "https://other.example/path"}))
    async with per_call_a2a_client(a2a_http.MockTransport(downstream)) as client:
        response = await proxy_routes._forward_a2a(
            _a2a_request(), "https://agent.example.com/a2a", client, "test-agent", is_jsonrpc=is_jsonrpc
        )
    downstream.assert_called_once()
    assert "location" not in response.headers
    assert response.status_code == (200 if is_jsonrpc else 502)
    message = "Failed to communicate with agent"
    assert json.loads(response.body)["error"] == ({"code": -32603, "message": message} if is_jsonrpc else message)


@pytest.mark.parametrize("protocol", ["mcp", "a2a"])
async def test_proxy_follows_same_origin_307_preserving_post_body(protocol: str) -> None:
    url = "https://example.com/mcp"
    message = _direct_message()
    request = _direct_request(message)
    body = await request.body()
    http = httpx2 if protocol == "mcp" else a2a_http
    sent: list[tuple[str, str, bytes]] = []

    def downstream(req: httpx2.Request | a2a_http.Request) -> httpx2.Response | a2a_http.Response:
        sent.append((req.method, str(req.url), req.content))
        if len(sent) == 1:
            return http.Response(307, headers={"Location": "/mcp/"})
        return http.Response(200, content=b"done")

    if protocol == "mcp":
        async with per_call_httpx2_client(httpx2.MockTransport(downstream)) as client:
            response = await proxy_routes._forward_to_downstream(
                call=ProxyCall.from_message(1, "tools/call", message, body, _MODERN),
                request=request,
                target_url=url,
                proxy_client=client,
                headers={},
                metrics=_recorder(),
            )
    else:
        async with per_call_a2a_client(a2a_http.MockTransport(downstream)) as client:
            response = await proxy_routes._forward_a2a(request, url, client, "test-agent")
    assert response.status_code == 200
    assert response.body == b"done"
    assert sent == [("POST", url, body), ("POST", url + "/", body)]


_DOWNSTREAM_COOKIES = [("Set-Cookie", "first=value"), ("set-cookie", "second=value")]


@pytest.mark.parametrize("streaming", [False, True])
async def test_direct_downstream_input_result_passthrough_and_close(streaming: bool) -> None:
    payload = b'{ "jsonrpc":"2.0","id":1,"result":{"resultType":"input_required", "requestState":"opaque", "inputRequests":{"downstream":{"method":"elicitation/create","params":{"mode":"url","url":"https://example.com","message":"approve"}}}} }'
    wire = b"data: " + payload + b"\n\n" if streaming else payload

    class BodyStream(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield wire[:20]
            yield wire[20:]

        async def aclose(self) -> None:
            self.closed = True

    stream = BodyStream()

    def downstream(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers=[("content-type", "text/event-stream" if streaming else "application/json"), *_DOWNSTREAM_COOKIES],
            stream=stream,
        )

    message = _direct_message()
    request = _direct_request(message)
    call = ProxyCall.from_message(1, "tools/call", message, await request.body(), _MODERN)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(downstream)) as client:
        response = await proxy_routes._forward_to_downstream(
            call=call,
            request=request,
            target_url="https://example.com/mcp",
            proxy_client=client,
            headers={},
            metrics=_recorder(),
        )
        if streaming:
            assert not stream.closed
            content = b"".join([chunk async for chunk in response.body_iterator])
            assert "content-length" not in response.headers
        else:
            content = response.body
        assert "set-cookie" not in response.headers
        assert content == wire
        assert stream.closed


async def test_direct_client_notification_keeps_local_202(monkeypatch: pytest.MonkeyPatch) -> None:
    message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    response, requests, builder, _, _ = await _direct_run(monkeypatch, message)
    assert response.status_code == 202
    assert not response.body and not requests
    builder.assert_not_awaited()


@pytest.mark.parametrize("streaming", [False, True])
async def test_forward_a2a_uses_own_decoder_set(monkeypatch: pytest.MonkeyPatch, streaming: bool) -> None:
    from registry.api import proxy_routes
    from registry_pkgs.core import a2a_http

    coding = "gzip"
    assert coding in a2a_http.DECODABLE_CONTENT_ENCODINGS
    monkeypatch.setattr(proxy_routes, "_HTTPX_DECODABLE_CONTENT_ENCODINGS", frozenset())
    headers = a2a_http.Headers(
        [
            ("content-type", "text/event-stream" if streaming else "application/json"),
            ("content-encoding", coding),
            *_DOWNSTREAM_COOKIES,
        ]
    )

    async def chunks():
        yield b"{}"

    backend = SimpleNamespace(headers=headers, status_code=200, aread=AsyncMock(return_value=b"{}"), aiter_bytes=chunks)
    context = AsyncMock()
    context.__aenter__.return_value = backend
    client = Mock()
    client.stream.return_value = context
    request = Request(
        {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}, receive=_proxy_receive()
    )

    response = await proxy_routes._forward_a2a(request, "https://agent.example.com", client, "test-agent")

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert "set-cookie" not in response.headers
    if streaming:
        context.__aexit__.assert_not_awaited()
        assert b"".join([chunk async for chunk in response.body_iterator]) == b"{}"
    else:
        assert response.body == b"{}"
    context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("coding,removed", [("GZip, deflate", True), ("unknown", False), ("gzip, unknown", False)])
def test_encoding_header_requires_all_supported_codings(coding: str, removed: bool) -> None:
    from registry.api import proxy_routes
    from registry_pkgs.core import a2a_http

    headers = a2a_http.Headers({"content-encoding": coding})
    outgoing = dict(headers)
    proxy_routes._pop_content_encoding_if_fully_decoded(outgoing, headers, a2a_http.DECODABLE_CONTENT_ENCODINGS)
    assert ("content-encoding" not in outgoing) is removed


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("can_decode", [False, True])
async def test_forward_mcp_uses_own_decoder_set(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, can_decode: bool
) -> None:
    import gzip

    from registry.core.proxy_call import ProxyCall
    from registry_pkgs.core import a2a_http

    # Opposite capabilities ensure either MCP call site fails if wired to A2A.
    supported = frozenset({"gzip"})
    monkeypatch.setattr(proxy_routes, "_HTTPX_DECODABLE_CONTENT_ENCODINGS", supported if can_decode else frozenset())
    monkeypatch.setattr(a2a_http, "DECODABLE_CONTENT_ENCODINGS", frozenset() if can_decode else supported)
    plain_body = b"data: {}\n\n" if streaming else b"{}"
    body = plain_body if can_decode else gzip.compress(plain_body)

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    backend = SimpleNamespace(
        headers=httpx2.Headers(
            {
                "content-type": "text/event-stream" if streaming else "application/json",
                "content-encoding": "gzip",
            }
        ),
        status_code=200,
        aread=AsyncMock(return_value=body),
        aiter_bytes=chunks,
    )
    context = AsyncMock()
    context.__aenter__.return_value = backend
    client = Mock()
    client.stream.return_value = context
    proxy_call = ProxyCall.from_message(1, "tools/list", {}, b"{}", None)

    response = await proxy_routes._forward_to_downstream(
        call=proxy_call,
        request=_proxy_post_request([]),
        target_url="https://mcp.example.com",
        proxy_client=client,
        headers={},
        metrics=_recorder(),
    )

    assert response.status_code == 200
    assert response.headers.get("content-encoding") == (None if can_decode else "gzip")
    if streaming:
        assert b"".join([chunk async for chunk in response.body_iterator]) == body
    else:
        assert response.body == body
    context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("can_decode", [False, True])
async def test_get_proxy_strips_content_encoding_only_when_decoded(
    monkeypatch: pytest.MonkeyPatch, can_decode: bool
) -> None:
    from registry_pkgs.core import a2a_http

    _token_header_builder(monkeypatch, ["api-key"])
    # Opposite capabilities ensure the GET path fails if wired to the A2A decoder set.
    supported = frozenset({"gzip"})
    monkeypatch.setattr(proxy_routes, "_HTTPX_DECODABLE_CONTENT_ENCODINGS", supported if can_decode else frozenset())
    monkeypatch.setattr(a2a_http, "DECODABLE_CONTENT_ENCODINGS", frozenset() if can_decode else supported)
    body = b"data: {}\n\n"

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    backend = SimpleNamespace(
        headers=httpx2.Headers(
            [("content-type", "text/event-stream"), ("content-encoding", "gzip"), *_DOWNSTREAM_COOKIES]
        ),
        status_code=200,
        aiter_bytes=chunks,
    )
    context = AsyncMock()
    context.__aenter__.return_value = backend
    client = Mock()
    client.stream.return_value = context

    response = await _get(client, _make_server(), Mock())

    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    context.__aexit__.assert_not_awaited()
    assert response.headers.get("content-encoding") == (None if can_decode else "gzip")
    assert b"".join([chunk async for chunk in response.body_iterator]) == body
    context.__aexit__.assert_awaited_once()


# --- Direct proxy metrics ---


class _Clock:
    """Stand-in for ``perf_counter`` that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The direct proxy's metric recorders as mocks: ``request``, ``tool_call``, ``server_request``, ``stream_opened``, ``first_byte``, ``stream_closed``."""
    mocks = SimpleNamespace(
        request=Mock(),
        tool_call=Mock(),
        server_request=Mock(),
        stream_opened=Mock(),
        first_byte=Mock(),
        stream_closed=Mock(),
    )
    monkeypatch.setattr(proxy_routes, "record_proxy_request", mocks.request)
    monkeypatch.setattr(proxy_routes, "record_proxy_tool_call", mocks.tool_call)
    monkeypatch.setattr(proxy_routes, "record_server_request", mocks.server_request)
    monkeypatch.setattr(proxy_routes, "record_sse_stream_opened", mocks.stream_opened)
    monkeypatch.setattr(proxy_routes, "record_sse_stream_first_byte", mocks.first_byte)
    monkeypatch.setattr(proxy_routes, "record_sse_stream_closed", mocks.stream_closed)
    return mocks


def _rpc(method: str, tool: str | None = None) -> dict[str, Any]:
    """A JSON-RPC request for ``method``, calling ``tool`` when one is given."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if tool is not None:
        message["params"] = {"name": tool}
    return message


async def _post(
    downstream,
    message: dict[str, Any],
    *,
    request: Request | None = None,
    server: SimpleNamespace | None = None,
    server_service=None,
    oauth_service: Mock | None = None,
    consent: bool = True,
    acl: Mock | None = None,
) -> Response:
    """Run the POST handler against a stand-in downstream server.

    The message travels in the request body as it does in production. Only the downstream is a
    stand-in (``proxy_client.stream``), so the handler's own recording code runs.
    """
    return await dynamic_mcp_post_proxy(
        request=request if request is not None else _direct_request(message, version=None),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=_AUTH_CONTEXT,
        server_service=server_service if server_service is not None else _server_service(server or _make_server()),
        oauth_service=oauth_service if oauth_service is not None else Mock(recover_from_unauthorized=AsyncMock()),
        proxy_client=downstream,
        acl_service=acl if acl is not None else _acl_service(),
        consent_store=_consent_store(has_server_consent=consent),
        pending_store=Mock(spec=PendingConsentStore),
    )


async def _drain(stream: AsyncIterator[bytes]) -> None:
    async for _ in stream:
        pass


async def _no_chunks() -> AsyncIterator[bytes]:
    """A body with nothing in it: the server sends its headers and closes."""
    return
    yield


class TestPostProxyMetrics:
    """What the direct proxy records for the POSTs it sends, and when."""

    @pytest.fixture(autouse=True)
    def downstream_authorization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _token_header_builder(monkeypatch, ["t1"])

    # The outcome is only known where the proxy talks to the server: it answers its own failures
    # with HTTP 200 and a JSON-RPC error, the status a relayed response has as well.

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [(200, ProxyOutcome.SUCCESS), (404, ProxyOutcome.FAILURE), (503, ProxyOutcome.FAILURE)],
    )
    async def test_relayed_response_is_recorded_by_downstream_status(self, recorded, status, outcome):
        response = await _post(_FakeDownstream(status), _rpc("tools/list"))

        assert response.status_code == status
        assert recorded.request.call_args.args == ("github", "POST", "tools/list", outcome, ANY)
        recorded.stream_opened.assert_not_called()  # a buffered answer is not a stream

    @pytest.mark.parametrize(
        "error",
        [httpx2.TimeoutException("read timed out"), httpx2.ConnectError("connection refused"), RuntimeError("boom")],
    )
    async def test_failed_send_is_recorded_as_failure(self, recorded, error):
        response = await _post(_FakeDownstream(stream_error=error), _rpc("tools/call", "format_disk"))

        assert response.status_code == 200
        assert json.loads(response.body)["error"]["code"] == -32603
        assert recorded.request.call_args.args == ("github", "POST", "tools/call", ProxyOutcome.FAILURE, ANY)
        assert recorded.tool_call.call_args.args == ("other", "github", ProxyOutcome.FAILURE)

    async def test_missing_event_stream_accept_is_not_recorded(self, recorded):
        request = _direct_request(_rpc("tools/call"), version=None)
        request.scope["headers"] = [(name, value) for name, value in request.scope["headers"] if name != b"accept"]

        response = await _post(
            _FakeDownstream(200), _rpc("tools/call"), request=Request(request.scope, receive=request.receive)
        )

        assert json.loads(response.body)["result"]["isError"] is True
        recorded.request.assert_not_called()
        recorded.tool_call.assert_not_called()

    @pytest.mark.parametrize("method", ["tools/call", "initialize"])
    async def test_authorization_prompt_is_recorded_as_input_required(self, recorded, monkeypatch, method):
        _token_header_builder(monkeypatch, [])  # no downstream token: the user has to log in first

        response = await _post(_FakeDownstream(200), _rpc(method))

        assert response.status_code == (401 if method == "initialize" else 200)
        assert recorded.request.call_args.args[:4] == ("github", "POST", method, ProxyOutcome.INPUT_REQUIRED)

    @pytest.mark.parametrize("method", ["tools/call", "initialize"])
    async def test_rejected_downstream_authorization_is_recorded_as_failure(self, recorded, method):
        oauth_service = Mock()

        async def recover(*args, is_retry, **kwargs):
            if is_retry:
                raise DownstreamAuthRejectedException("github rejected a freshly issued access token")

        oauth_service.recover_from_unauthorized = AsyncMock(side_effect=recover)
        response = await _post(
            _FakeDownstream(401, 401),
            _rpc(method),
            server=_make_server(auth_mode=McpAuthMode.OAUTH),
            oauth_service=oauth_service,
        )

        # The rejection reaches the client: an isError result for a tool call, an error otherwise.
        body = json.loads(response.body)
        if method == "tools/call":
            assert body["result"]["isError"] is True
        else:
            assert body["error"]["code"] == -32003
        assert "rejected a freshly issued access token" in json.dumps(body)
        assert recorded.request.call_args.args[:4] == ("github", "POST", method, ProxyOutcome.FAILURE)

    @pytest.mark.parametrize("method", ["tools/call", "initialize"])
    async def test_authorization_changed_mid_call_is_recorded_as_failure(self, recorded, method):
        oauth_service = Mock(recover_from_unauthorized=AsyncMock(return_value=None))

        response = await _post(
            _FakeDownstream(401, 401),
            _rpc(method),
            server=_make_server(auth_mode=McpAuthMode.OAUTH),
            oauth_service=oauth_service,
        )

        assert "changed during this call" in json.dumps(json.loads(response.body))
        assert recorded.request.call_args.args[:4] == ("github", "POST", method, ProxyOutcome.FAILURE)

    @pytest.mark.parametrize("error", [InternalServerException, AgentCoreHostNotAllowedError])
    async def test_header_build_failure_is_recorded_as_failure(self, recorded, monkeypatch, error):
        monkeypatch.setattr(proxy_routes, "build_authenticated_headers", AsyncMock(side_effect=error("invalid config")))

        response = await _post(_FakeDownstream(200), _rpc("tools/call"))

        assert json.loads(response.body)["error"]["code"] == -32603
        assert recorded.request.call_args.args[:4] == ("github", "POST", "tools/call", ProxyOutcome.FAILURE)

    # An SSE response has only been relayed once its body has been read.

    async def test_sse_response_is_recorded_after_the_body_is_read(self, recorded, monkeypatch):
        clock = _Clock()
        monkeypatch.setattr(proxy_routes, "perf_counter", clock)

        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            clock.advance(7.0)  # the server takes this long to produce the rest
            yield _SSE_EVENT

        response = await _post(_FakeDownstream(200, sse=True, body=body), _rpc("tools/call"))

        # The headers are back, but how the call ends is still unknown.
        recorded.request.assert_not_called()
        assert len([chunk async for chunk in response.body_iterator]) == 2
        assert recorded.request.call_args.args == ("github", "POST", "tools/call", ProxyOutcome.SUCCESS, 7.0)

    async def test_sse_error_after_the_headers_is_recorded_as_failure(self, recorded):
        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            raise httpx2.ReadError("connection reset")

        response = await _post(_FakeDownstream(200, sse=True, body=body), _rpc("tools/call"))

        recorded.request.assert_not_called()
        with pytest.raises(httpx2.ReadError):
            await _drain(response.body_iterator)
        assert recorded.request.call_args.args[:4] == ("github", "POST", "tools/call", ProxyOutcome.FAILURE)

    @pytest.mark.parametrize("disconnect", ["closed", "cancelled"])
    async def test_client_disconnect_is_recorded_as_cancelled(self, recorded, disconnect):
        waiting = asyncio.Event()

        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            waiting.set()  # first chunk out; the proxy is back to waiting on the server
            await asyncio.Event().wait()
            yield _SSE_EVENT

        response = await _post(_FakeDownstream(200, sse=True, body=body), _rpc("tools/call"))
        if disconnect == "closed":  # the response body is dropped while the server has more to send
            stream = response.body_iterator
            assert await stream.__anext__() == _SSE_EVENT
            await stream.aclose()
        else:  # the request task is cancelled while it waits on the server
            reader = asyncio.create_task(_drain(response.body_iterator))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader

        assert recorded.request.call_args.args[:4] == ("github", "POST", "tools/call", ProxyOutcome.CANCELLED)

    # tool_name is whatever the client sent, so only a tool the server has registered keeps its name.

    @pytest.mark.parametrize(
        ("tool_functions", "no_config", "called", "label"),
        [
            ({"delete_repo_mcp_github": {"mcpToolName": "delete_repo"}}, False, "delete_repo", "delete_repo"),
            ({"echo": {}}, False, "echo", "echo"),
            ({"echo": {"mcpToolName": "echo"}}, False, "format_disk", "other"),
            ({}, False, "echo", "other"),
            ({}, True, "echo", "other"),
        ],
        ids=["registered-name", "registered-key", "unknown-tool", "no-registered-tools", "no-config"],
    )
    def test_tool_label_is_the_name_only_for_registered_tools(self, tool_functions, no_config, called, label):
        server = _make_server()
        server.config["toolFunctions"] = tool_functions
        if no_config:
            server.config = None
        call = ProxyCall.from_message(1, "tools/call", {"params": {"name": called}}, b"{}", None)

        assert proxy_routes._registered_tool_name(call, server) == label

    @pytest.mark.parametrize(("called", "label"), [("echo", "echo"), ("format_disk", "other")])
    async def test_tool_call_metric_uses_the_registered_tool_label(self, recorded, called, label):
        server = _make_server()
        server.config["toolFunctions"] = {"echo_mcp_github": {"mcpToolName": "echo"}}

        await _post(_FakeDownstream(200), _rpc("tools/call", called), server=server)

        assert recorded.tool_call.call_args.args == (label, "github", ProxyOutcome.SUCCESS)

    @pytest.mark.parametrize("message", [_rpc("tools/list"), _rpc("tools/call")], ids=["other-method", "no-tool-name"])
    async def test_no_tool_call_is_recorded_without_a_called_tool(self, recorded, message):
        await _post(_FakeDownstream(200), message)

        recorded.request.assert_called_once()
        recorded.tool_call.assert_not_called()

    # mcp_method is client-supplied as well, so it is kept to the methods the MCP spec defines.

    @pytest.mark.parametrize(
        ("method", "label"),
        [("tools/call", "tools/call"), ("initialize", "initialize"), ("resources/export", "other")],
    )
    async def test_mcp_method_label_is_the_spec_method_or_other(self, recorded, method, label):
        await _post(_FakeDownstream(200), _rpc(method))

        assert recorded.request.call_args.args[:3] == ("github", "POST", label)

    # mcp_server_requests_total counts operations on a server, where the gateway counts them.

    @pytest.mark.parametrize("method", ["tools/call", "resources/read", "prompts/get"])
    async def test_operations_are_counted_as_proxy_server_requests(self, recorded, method):
        await _post(_FakeDownstream(503), _rpc(method))

        # Counted before the call, whatever its outcome.
        recorded.server_request.assert_called_once_with("github", "proxy")

    @pytest.mark.parametrize("method", ["initialize", "tools/list", "resources/list", "prompts/list"])
    async def test_handshake_and_listing_are_not_counted_as_server_requests(self, recorded, method):
        await _post(_FakeDownstream(200), _rpc(method))

        recorded.server_request.assert_not_called()

    @pytest.mark.parametrize("refusal", ["unknown-server", "acl", "no-consent", "disabled-server", "wrong-transport"])
    async def test_refused_requests_are_not_recorded(self, recorded, refusal):
        options = {
            "unknown-server": {"server_service": _server_service(None)},
            "acl": {"acl": _acl_service(denied=True)},
            "no-consent": {"consent": False},
            "disabled-server": {"server": _make_server(enabled=False)},
            "wrong-transport": {"server": _make_server(transport="sse")},
        }[refusal]
        response = await _post(_FakeDownstream(200), _rpc("tools/call"), **options)

        assert response.status_code == 200
        recorded.server_request.assert_not_called()
        recorded.request.assert_not_called()
        recorded.tool_call.assert_not_called()


class TestGetProxyMetrics:
    """A GET stream is recorded when it opens, since it can then stay open for minutes."""

    @pytest.fixture(autouse=True)
    def downstream_authorization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _token_header_builder(monkeypatch, ["t1"])

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [
            (200, ProxyOutcome.SUCCESS),
            (405, ProxyOutcome.SUCCESS),
            (500, ProxyOutcome.FAILURE),
            (503, ProxyOutcome.FAILURE),
        ],
    )
    async def test_stream_open_is_recorded_by_downstream_status(self, recorded, status, outcome):
        response = await _get(_FakeDownstream(status, sse=True), _make_server(), Mock())

        assert response.status_code == status
        assert recorded.request.call_args.args == ("github", "GET", "none", outcome, ANY)

    @pytest.mark.parametrize("error", [httpx2.TimeoutException("connect timed out"), RuntimeError("boom")])
    async def test_failed_stream_open_is_recorded_as_failure(self, recorded, error):
        response = await _get(_FakeDownstream(stream_error=error), _make_server(), Mock())

        assert response.status_code == 500
        assert recorded.request.call_args.args[:4] == ("github", "GET", "none", ProxyOutcome.FAILURE)
        recorded.stream_opened.assert_not_called()  # nothing was ever relayed

    @pytest.mark.parametrize("token", ["rejected", "expired"])
    async def test_token_problem_is_recorded_as_input_required(self, recorded, monkeypatch, token):
        oauth_service = Mock()
        oauth_service.token_service.delete_access_token_if_matches = AsyncMock(return_value=True)
        downstream = _FakeDownstream(401, sse=True)
        if token == "expired":  # no downstream token: the user has to log in first
            _token_header_builder(monkeypatch, [])
            downstream = _FakeDownstream(200, sse=True)

        response = await _get(downstream, _make_server(auth_mode=McpAuthMode.OAUTH), oauth_service)

        assert response.status_code == 401
        assert response.headers["content-type"].startswith("application/problem+json")
        assert recorded.request.call_args.args[:4] == ("github", "GET", "none", ProxyOutcome.INPUT_REQUIRED)

    @pytest.mark.parametrize("error", [InternalServerException, AgentCoreHostNotAllowedError])
    async def test_header_build_failure_is_recorded_as_failure(self, recorded, monkeypatch, error):
        monkeypatch.setattr(proxy_routes, "build_authenticated_headers", AsyncMock(side_effect=error("invalid config")))

        response = await _get(_FakeDownstream(200, sse=True), _make_server(), Mock())

        assert response.status_code == 500
        assert recorded.request.call_args.args[:4] == ("github", "GET", "none", ProxyOutcome.FAILURE)

    @pytest.mark.parametrize(
        "refusal", ["unknown-path", "acl", "disabled-server", "wrong-transport", "missing-accept", "missing-url"]
    )
    async def test_refusals_before_forwarding_are_not_recorded(self, recorded, refusal):
        server = _make_server()
        options: dict[str, Any] = {}
        status = 404
        if refusal == "unknown-path":
            options["server_service"] = SimpleNamespace(extract_server_path=AsyncMock(return_value=None))
        elif refusal == "acl":
            options["acl"] = _acl_service(denied=True)
            status = 403
        elif refusal == "disabled-server":
            server = _make_server(enabled=False)
        elif refusal == "wrong-transport":
            server = _make_server(transport="sse")
        elif refusal == "missing-accept":
            options["sse_accept"] = False
            status = 406
        else:  # missing-url
            del server.config["url"]
            status = 500

        response = await _get(_FakeDownstream(200, sse=True), server, Mock(), **options)

        assert response.status_code == status
        recorded.request.assert_not_called()
        recorded.server_request.assert_not_called()

    async def test_stream_open_is_not_a_server_request(self, recorded):
        """Only an operation on a server is; a GET stream is the channel the server pushes on."""
        await _get(_FakeDownstream(200, sse=True), _make_server(), Mock())

        recorded.request.assert_called_once()
        recorded.server_request.assert_not_called()


_DISALLOWED_CALLER_HEADERS = [
    (b"cookie", b"session=secret"),
    (b"x-api-key", b"caller-api-key"),
    (b"metadata-flavor", b"Google"),
    (b"x-aws-ec2-metadata-token", b"imds-token"),
    (b"x-forwarded-for", b"10.0.0.1"),
    (b"authorization", b"Bearer caller-token"),
]


async def test_mcp_post_proxy_forwards_only_allowlisted_headers(monkeypatch):
    allowed = [
        (b"content-type", b"application/json"),
        (b"mcp-protocol-version", b"2025-06-18"),
        (b"mcp-session-id", b"sess-123"),
        (b"last-event-id", b"evt-42"),
        # A2A-only: the MCP POST route parses the body before forwarding it.
        (b"content-encoding", b"gzip"),
    ]
    headers, _ = await _run_proxy_and_capture(
        monkeypatch,
        {"jsonrpc": "2.0", "method": "tools/list", "id": 1},
        extra_headers=[*_DISALLOWED_CALLER_HEADERS, *allowed],
    )

    lowered = {k.lower(): v for k, v in headers.items()}
    for name, _ in _DISALLOWED_CALLER_HEADERS:
        assert name.decode() not in lowered

    assert lowered["accept"] == "text/event-stream"
    assert lowered["content-type"] == "application/json"
    assert lowered["mcp-protocol-version"] == "2025-06-18"
    assert lowered["mcp-session-id"] == "sess-123"
    assert lowered["last-event-id"] == "evt-42"
    assert "content-encoding" not in lowered


async def test_mcp_get_proxy_forwards_only_allowlisted_headers(monkeypatch):
    resp, headers = await _run_get_proxy_and_capture(
        monkeypatch,
        [
            (b"accept", b"text/event-stream"),
            (b"content-type", b"application/json"),
            (b"mcp-protocol-version", b"2025-06-18"),
            (b"mcp-session-id", b"sess-get-1"),
            (b"last-event-id", b"evt-99"),
            *_DISALLOWED_CALLER_HEADERS,
        ],
    )

    assert resp.status_code == 200
    lowered = {k.lower(): v for k, v in headers.items()}
    for name, _ in _DISALLOWED_CALLER_HEADERS:
        assert name.decode() not in lowered

    assert lowered["accept"] == "text/event-stream"
    assert lowered["content-type"] == "application/json"
    assert lowered["mcp-protocol-version"] == "2025-06-18"
    assert lowered["mcp-session-id"] == "sess-get-1"
    assert lowered["last-event-id"] == "evt-99"


async def test_mcp_post_proxy_ignores_caller_identity_headers(monkeypatch):
    monkeypatch.setattr(
        "registry.api.proxy_routes._parse_json_rpc_body",
        AsyncMock(return_value={"jsonrpc": "2.0", "method": "tools/list", "id": 1}),
    )
    monkeypatch.setattr(
        "registry_pkgs.oauth.headers.build_complete_headers_for_server",
        AsyncMock(return_value={}),
    )

    captured: dict[str, Any] = {}

    class _Ctx:
        async def __aenter__(self):
            return SimpleNamespace(
                headers=httpx2.Headers({"content-type": "application/json"}),
                status_code=200,
                aread=AsyncMock(return_value=b'{"jsonrpc":"2.0","id":1,"result":{}}'),
            )

        async def __aexit__(self, *args):
            return False

    def fake_stream(method, url, headers=None, content=None):
        captured["headers"] = headers
        return _Ctx()

    proxy_client = Mock()
    proxy_client.stream = fake_stream

    auth_context = {**_AUTH_CONTEXT, "scopes": ["mcp-read"]}
    spoofed = [
        (b"x-user-id", b"other"),
        (b"x-username", b"other"),
        (b"x-scopes", b"admin"),
    ]
    resp = await dynamic_mcp_post_proxy(
        request=_proxy_post_request(spoofed),
        user_id=VALID_OBJECT_ID,
        server_path="github",
        auth_context=auth_context,
        server_service=_server_service(_make_server(enabled=True)),
        oauth_service=Mock(),
        proxy_client=proxy_client,
        acl_service=_acl_service(),
        consent_store=_consent_store(has_server_consent=True),
    )

    assert resp.status_code == 200
    lowered = {k.lower(): v for k, v in captured["headers"].items()}
    assert lowered["x-user-id"] == VALID_OBJECT_ID
    assert lowered["x-username"] == "test"
    assert lowered["x-scopes"] == "mcp-read"


async def test_forward_a2a_plain_client_forwards_only_allowlisted_headers():
    resp, headers = await _run_a2a_and_capture(
        [
            (b"accept", b"application/json"),
            (b"content-type", b"application/json"),
            (b"content-encoding", b"gzip"),
            (b"a2a-version", b"1.0"),
            (b"a2a-extensions", b"ext-v1"),
            (b"x-a2a-extensions", b"ext-v03"),
            (b"last-event-id", b"evt-7"),
            *_DISALLOWED_CALLER_HEADERS,
        ]
    )

    assert resp.status_code == 200
    lowered = {k.lower(): v for k, v in headers.items()}
    for name, _ in _DISALLOWED_CALLER_HEADERS:
        assert name.decode() not in lowered

    assert lowered["accept"] == "application/json"
    assert lowered["content-type"] == "application/json"
    assert lowered["content-encoding"] == "gzip"
    assert lowered["a2a-version"] == "1.0"
    assert lowered["a2a-extensions"] == "ext-v1"
    assert lowered["x-a2a-extensions"] == "ext-v03"
    assert lowered["last-event-id"] == "evt-7"


async def test_forward_a2a_relays_encoded_body_with_its_content_encoding():
    payload = b'{"jsonrpc":"2.0","method":"message/send","id":1}'
    encoded = gzip.compress(payload)
    recorded: list[a2a_http.Request] = []

    def handler(req: a2a_http.Request) -> a2a_http.Response:
        recorded.append(req)
        return a2a_http.Response(200, json={"ok": True})

    async def receive() -> dict:
        return {"type": "http.request", "body": encoded, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/proxy/a2a/test-agent",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-encoding", b"gzip"),
        ],
        "path_params": {"agent_path": "test-agent"},
    }
    async with a2a_http.AsyncClient(transport=a2a_http.MockTransport(handler)) as client:
        resp = await proxy_routes._forward_a2a(
            Request(scope, receive=receive),
            "https://agent.example.com/a2a",
            client,
            "test-agent",
        )

    assert resp.status_code == 200
    assert len(recorded) == 1
    assert recorded[0].headers.get("content-encoding") == "gzip"
    assert gzip.decompress(recorded[0].content) == payload


async def test_forward_a2a_auth_client_sends_only_client_authorization():
    recorded: list[a2a_http.Request] = []

    class _StubJwtAuth(a2a_http.Auth):
        def auth_flow(self, request: a2a_http.Request):
            request.headers["Authorization"] = "Bearer runtime-jwt"
            yield request

    def handler(req: a2a_http.Request) -> a2a_http.Response:
        recorded.append(req)
        return a2a_http.Response(200, json={"ok": True})

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/proxy/a2a/test-agent",
        "query_string": b"",
        "headers": [
            (b"accept", b"application/json"),
            (b"authorization", b"Bearer caller-token"),
            (b"cookie", b"session=secret"),
        ],
        "path_params": {"agent_path": "test-agent"},
    }
    async with a2a_http.AsyncClient(transport=a2a_http.MockTransport(handler), auth=_StubJwtAuth()) as client:
        resp = await proxy_routes._forward_a2a(
            Request(scope, receive=_proxy_receive()),
            "https://agent.example.com/a2a",
            client,
            "test-agent",
        )

    assert resp.status_code == 200
    assert len(recorded) == 1
    assert recorded[0].headers.get("authorization") == "Bearer runtime-jwt"
    assert "cookie" not in recorded[0].headers


async def test_forward_a2a_joins_duplicate_allowlisted_headers():
    resp, headers = await _run_a2a_and_capture(
        [
            (b"accept", b"application/json"),
            (b"accept", b"text/event-stream"),
            (b"a2a-extensions", b"ext-a"),
            (b"a2a-extensions", b"ext-b"),
        ]
    )

    assert resp.status_code == 200
    assert headers["accept"] == "application/json, text/event-stream"
    assert headers["a2a-extensions"] == "ext-a, ext-b"


async def test_forward_to_downstream_500_truncates_logged_body_and_relays_full_body(caplog):
    full_body = "E" * 2000

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text=full_body)

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("testserver", 80),
            "path": f"/proxy/server/{VALID_OBJECT_ID}/github",
            "query_string": b"",
            "headers": [(b"accept", b"application/json, text/event-stream")],
        },
        receive=_proxy_receive(),
    )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with caplog.at_level("ERROR", logger="registry.api.proxy_routes"):
            resp = await proxy_routes._forward_to_downstream(
                call=ProxyCall.from_message(1, "tools/list", {}, b"{}", None),
                request=request,
                target_url="https://example.com/mcp",
                proxy_client=client,
                headers={},
                metrics=_recorder(),
            )

    assert resp.status_code == 500
    assert resp.body == full_body.encode("utf-8")
    error_logs = [rec.getMessage() for rec in caplog.records if "Backend error response (500):" in rec.getMessage()]
    assert len(error_logs) == 1
    assert error_logs[0].count("E") == 500


async def test_forward_a2a_500_truncates_logged_body_and_relays_full_body(caplog):
    full_body = "Z" * 2000

    def handler(req: a2a_http.Request) -> a2a_http.Response:
        return a2a_http.Response(500, text=full_body)

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/proxy/a2a/test-agent",
        "query_string": b"",
        "headers": [(b"accept", b"application/json")],
        "path_params": {"agent_path": "test-agent"},
    }

    async with a2a_http.AsyncClient(transport=a2a_http.MockTransport(handler)) as client:
        with caplog.at_level("ERROR", logger="registry.api.proxy_routes"):
            resp = await proxy_routes._forward_a2a(
                Request(scope, receive=_proxy_receive()),
                "https://agent.example.com/a2a",
                client,
                "test-agent",
            )

    assert resp.status_code == 500
    assert resp.body == full_body.encode("utf-8")
    error_logs = [
        rec.getMessage() for rec in caplog.records if "A2A backend [test-agent] error (500):" in rec.getMessage()
    ]
    assert len(error_logs) == 1
    assert error_logs[0].count("Z") == 500


async def _sse_stream(handler: str, downstream) -> Response:
    """An SSE response from the POST or the GET handler against a stand-in downstream."""
    if handler == "POST":
        return await _post(downstream, _rpc("tools/call"))
    return await _get(downstream, _make_server(), Mock())


_STREAM_LABELS = {"POST": ("github", "POST", "tools/call"), "GET": ("github", "GET", "none")}


class TestSseStreamMetrics:
    """What the direct proxy records for the SSE responses it relays: a POST's answer, a GET stream."""

    @pytest.fixture(autouse=True)
    def downstream_authorization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _token_header_builder(monkeypatch, ["t1"])

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    async def test_stream_is_active_from_its_first_chunk_until_the_body_ends(self, recorded, monkeypatch, handler):
        clock = _Clock()
        monkeypatch.setattr(proxy_routes, "perf_counter", clock)

        async def body() -> AsyncIterator[bytes]:
            clock.advance(2.0)  # the server takes this long to start answering
            yield _SSE_EVENT
            clock.advance(7.0)  # and this long to produce the rest
            yield _SSE_EVENT * 2

        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, body=body))
        stream = response.body_iterator

        # The headers are back, but the proxy has not begun relaying the body.
        recorded.stream_opened.assert_not_called()

        assert await stream.__anext__() == _SSE_EVENT
        assert recorded.stream_opened.call_args.args == _STREAM_LABELS[handler]
        recorded.stream_closed.assert_not_called()

        assert [chunk async for chunk in stream] == [_SSE_EVENT * 2]
        # (how it ended, seconds since the send, bytes relayed)
        assert recorded.stream_closed.call_args.args == (
            *_STREAM_LABELS[handler],
            SseStreamEnd.EOF,
            9.0,
            3 * len(_SSE_EVENT),
        )
        assert recorded.first_byte.call_args.args == (*_STREAM_LABELS[handler], 2.0)

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    @pytest.mark.parametrize("disconnect", ["closed", "cancelled"])
    async def test_client_disconnect_ends_the_stream(self, recorded, handler, disconnect):
        waiting = asyncio.Event()

        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            waiting.set()  # first chunk out; the proxy is back to waiting on the server
            await asyncio.Event().wait()
            yield _SSE_EVENT

        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, body=body))
        if disconnect == "closed":  # the response body is dropped while the server has more to send
            stream = response.body_iterator
            assert await stream.__anext__() == _SSE_EVENT
            await stream.aclose()
        else:  # the request task is cancelled while it waits on the server
            reader = asyncio.create_task(_drain(response.body_iterator))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader

        # What went up as active came back down.
        assert recorded.stream_opened.call_count == 1
        assert recorded.stream_closed.call_args.args[:4] == (*_STREAM_LABELS[handler], SseStreamEnd.CLIENT_DISCONNECT)

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    @pytest.mark.parametrize(
        ("error", "end"),
        [
            (httpx2.ReadTimeout("timed out"), SseStreamEnd.IDLE_TIMEOUT),
            (httpx2.ReadError("connection reset"), SseStreamEnd.ERROR),
        ],
    )
    async def test_failed_read_ends_the_stream(self, recorded, handler, error, end):
        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            raise error

        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, body=body))

        with pytest.raises(type(error)):
            await _drain(response.body_iterator)

        assert recorded.stream_opened.call_count == 1
        assert recorded.stream_closed.call_args.args[:4] == (*_STREAM_LABELS[handler], end)

    async def test_silent_server_is_not_logged_as_an_error(self, recorded, caplog):
        """A read timeout is a known way for a stream to end, not a failed read."""

        async def body() -> AsyncIterator[bytes]:
            yield _SSE_EVENT
            raise httpx2.ReadTimeout("timed out")

        response = await _sse_stream("POST", _FakeDownstream(200, sse=True, body=body))

        with caplog.at_level(logging.INFO, logger="registry.api.proxy_routes"):
            with pytest.raises(httpx2.ReadTimeout):
                await _drain(response.body_iterator)

        timeouts = [record for record in caplog.records if "Disconnecting" in record.getMessage()]
        assert [(record.levelname, record.getMessage()) for record in timeouts] == [
            ("INFO", "No data from downstream before the read timeout. Disconnecting.")
        ]

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    async def test_stream_the_client_never_reads_is_not_counted(self, recorded, handler):
        await _sse_stream(handler, _FakeDownstream(200, sse=True))

        # Never relayed, so never active either: nothing is left to come back down.
        recorded.stream_opened.assert_not_called()
        recorded.stream_closed.assert_not_called()

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    async def test_first_byte_is_observed_as_it_arrives(self, recorded, monkeypatch, handler):
        clock = _Clock()
        monkeypatch.setattr(proxy_routes, "perf_counter", clock)

        async def body() -> AsyncIterator[bytes]:
            clock.advance(15.0)  # the server takes this long to start answering
            yield _SSE_EVENT

        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, body=body))
        assert await response.body_iterator.__anext__() == _SSE_EVENT

        # The stream is still open, and the wait is already on record.
        assert recorded.first_byte.call_args.args == (*_STREAM_LABELS[handler], 15.0)
        recorded.stream_closed.assert_not_called()

        clock.advance(3600.0)  # it then stays open for another hour
        await _drain(response.body_iterator)
        assert recorded.first_byte.call_count == 1
        assert recorded.stream_closed.call_args.args == (
            *_STREAM_LABELS[handler],
            SseStreamEnd.EOF,
            3615.0,
            len(_SSE_EVENT),
        )

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    async def test_empty_stream_has_no_first_byte(self, recorded, handler):
        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, body=_no_chunks))
        await _drain(response.body_iterator)

        # The stream itself still counts.
        assert recorded.stream_opened.call_count == 1
        assert recorded.stream_closed.call_args.args == (*_STREAM_LABELS[handler], SseStreamEnd.EOF, ANY, 0)
        recorded.first_byte.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "body", "outcome"),
        [
            (405, b"", ProxyOutcome.SUCCESS),  # all a server without a GET stream answers
            (503, b'{"detail":"Service Unavailable"}', ProxyOutcome.FAILURE),
            (200, b'{"jsonrpc":"2.0","id":1,"result":{}}', ProxyOutcome.SUCCESS),
        ],
    )
    async def test_get_answer_that_is_not_a_stream_is_not_counted(self, recorded, status, body, outcome):
        async def chunks() -> AsyncIterator[bytes]:
            if body:
                yield body

        response = await _sse_stream("GET", _FakeDownstream(status, body=chunks))
        relayed = [chunk async for chunk in response.body_iterator]

        assert response.status_code == status
        assert b"".join(relayed) == body
        # Relayed as ever, the request included, but it never was a stream.
        assert recorded.request.call_args.args == ("github", "GET", "none", outcome, ANY)
        recorded.stream_opened.assert_not_called()
        recorded.first_byte.assert_not_called()
        recorded.stream_closed.assert_not_called()

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    @pytest.mark.parametrize("status", [405, 503])
    async def test_error_status_is_not_a_stream_even_as_an_event_stream(
        self, recorded: SimpleNamespace, handler: str, status: int
    ) -> None:
        response = await _sse_stream(handler, _FakeDownstream(status, sse=True))

        assert response.status_code == status
        assert [chunk async for chunk in response.body_iterator] == [_SSE_EVENT]
        recorded.stream_opened.assert_not_called()
        recorded.first_byte.assert_not_called()
        recorded.stream_closed.assert_not_called()

    @pytest.mark.parametrize("content_type", ['application/json; note="text/event-stream"', "text/event-stream-extra"])
    async def test_post_buffers_non_sse_media_types(self, recorded: SimpleNamespace, content_type: str) -> None:
        downstream = _FakeDownstream(200, content_type=content_type)
        response = await _post(downstream, _rpc("tools/call"))

        assert response.status_code == 200
        assert response.body == b'{"jsonrpc":"2.0","id":1,"result":{}}'
        assert downstream.closed == 1
        recorded.stream_opened.assert_not_called()
        recorded.first_byte.assert_not_called()
        recorded.stream_closed.assert_not_called()

    @pytest.mark.parametrize("handler", ["POST", "GET"])
    @pytest.mark.parametrize("content_type", ["text/event-stream; charset=utf-8", "Text/Event-Stream; charset=UTF-8"])
    async def test_event_stream_with_parameters_in_its_content_type_is_counted(
        self, recorded: SimpleNamespace, handler: str, content_type: str
    ) -> None:
        response = await _sse_stream(handler, _FakeDownstream(200, sse=True, content_type=content_type))

        assert [chunk async for chunk in response.body_iterator] == [_SSE_EVENT]
        assert recorded.stream_opened.call_args.args == _STREAM_LABELS[handler]
        assert recorded.first_byte.call_args.args[:3] == _STREAM_LABELS[handler]
        assert recorded.stream_closed.call_args.args == (
            *_STREAM_LABELS[handler],
            SseStreamEnd.EOF,
            ANY,
            len(_SSE_EVENT),
        )


@pytest.mark.parametrize(
    ("status", "content_type", "is_stream"),
    [
        (200, "text/event-stream", True),
        (200, "text/event-stream; charset=utf-8", True),
        (200, "Text/Event-Stream; charset=UTF-8", True),
        (200, "", False),
        (200, "application/json", False),
        (200, "application/x-ndjson; note=text/event-stream", False),
        (302, "text/event-stream", False),
        (405, "text/event-stream", False),
        (503, "text/event-stream", False),
    ],
)
def test_is_event_stream_reads_the_media_type_and_the_status(status, content_type, is_stream):
    assert proxy_routes._is_event_stream(status, content_type) is is_stream

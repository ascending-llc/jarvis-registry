"""Integration coverage for the stateless MCP gateway.

Each "pod" is a full app built by the production ``create_app`` (real auth middleware, the mounted MCP app
wrapped in ``ClientInfoCaptureMiddleware``) with its own FastMCP session manager. Pods share only a fake
Redis. A request with no ``Mcp-Session-Id`` affinity is served by any pod, a stale session id is ignored
rather than 404'd, and the capability a client declares in ``initialize`` on one pod decides whether
another pod answers a ``tools/call`` with a ``-32042`` URL elicitation or the plain-text fallback.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from beanie import PydanticObjectId
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from fastapi import FastAPI
from mcp import Client
from mcp.client.caching import InMemoryResponseCacheStore
from mcp.client.session import ClientRequestContext, ElicitationFnT
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.inbound import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
)
from mcp.types import (
    CallToolResult,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequestParams,
    ElicitResult,
    EmbeddedResource,
    Implementation,
    TextContent,
    UrlElicitationCapability,
)
from starlette.testclient import TestClient

from registry.app_factory import create_app
from registry.constants import UrlElicitationInputKey
from registry.core.config import settings
from registry.core.mcp_downstream import DownstreamEraCache
from registry.mcpgw import create_gateway_mcp_app
from registry.mcpgw.core.client_info_store import ClientInfoStore
from registry.mcpgw.tools import server as server_tools
from registry_pkgs.core.consent_store import ConsentStore, PendingConsentStore
from registry_pkgs.core.exceptions import UrlElicitationRequiredException
from registry_pkgs.core.jwt_tokens import mint_managed_agent_token
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from tests.mcp_downstream_support import sdk_endpoint

pytestmark = [pytest.mark.integration]

USER_ID = "507f1f77bcf86cd799439011"
CLIENT_ID = "mcp-client-abc"  # DCR id -> cached under (user, client) without a jti
SERVER_ID = str(PydanticObjectId())
_MCP_PATH = "/proxy/mcpgw/mcp"
_MCP_ACCEPT = "application/json, text/event-stream"
_URL_ELICITATION_REQUIRED = -32042
_MODERN_VERSION = "2026-07-28"


@pytest.fixture(autouse=True)
def _disable_dns_rebinding_protection(monkeypatch: pytest.MonkeyPatch):
    """TestClient sends Host: testserver, which the gateway's DNS-rebinding guard would reject (421).
    That guard is orthogonal to statelessness, so turn it off for these transport-level tests."""
    monkeypatch.setattr(settings, "mcpgw_enable_dns_rebinding_protection", False)


@pytest.fixture(autouse=True)
def _no_downstream_auth_headers(monkeypatch: pytest.MonkeyPatch):
    """Downstream auth-header building is out of scope here; pass the base headers through."""

    async def _passthrough(*, additional_headers: dict[str, str], **_kwargs) -> dict[str, str]:
        return dict(additional_headers)

    monkeypatch.setattr(server_tools, "build_authenticated_headers", _passthrough)


def _server_doc(enabled: object = True) -> SimpleNamespace:
    config: dict[str, Any] = {
        "enabled": enabled,
        "requiresInit": False,
        "type": "streamable-http",
        "url": "https://downstream.example/mcp",
    }
    return SimpleNamespace(
        id=PydanticObjectId(SERVER_ID),
        path="/github",
        serverName="github",
        mcp_auth_mode=server_tools.McpAuthMode.NONE,
        config=config,
        is_enabled=ExtendedMCPServer.is_enabled.fget(SimpleNamespace(config=config)),
        is_tool_disabled=lambda _name: False,
    )


def _container_stub(
    redis: FakeServer,
    *,
    has_consent: bool,
    downstream_transport: httpx2.AsyncBaseTransport | None = None,
) -> SimpleNamespace:
    """A per-pod container: its own ClientInfoStore and mocks, sharing only the Redis stand-in."""
    server_service = MagicMock()
    server_service.get_server_by_id = AsyncMock(return_value=_server_doc())
    acl_service = MagicMock()
    acl_service.get_accessible_resource_ids = AsyncMock(return_value={SERVER_ID})
    redis_client = FakeAsyncRedis(server=redis, decode_responses=True)
    consent_store = MagicMock(spec=ConsentStore)
    consent_store.has_server_consent.return_value = has_consent
    return SimpleNamespace(
        mcpgw_downstream_transport=downstream_transport or MagicMock(),
        mcpgw_downstream_response_cache=InMemoryResponseCacheStore(),
        downstream_era_cache=DownstreamEraCache(redis_client, settings.redis_key_prefix),
        a2a_client_registry=MagicMock(),
        server_service=server_service,
        mcp_server_repo=MagicMock(),
        a2a_agent_repo=MagicMock(),
        search_service=MagicMock(),
        oauth_service=MagicMock(),
        client_info_store=ClientInfoStore(redis_client, settings.redis_key_prefix, settings.jwt_token_config),
        acl_service=acl_service,
        consent_store=consent_store,
        pending_consent_store=MagicMock(spec=PendingConsentStore),
    )


def _make_pod(container: SimpleNamespace) -> FastAPI:
    """Build one pod the way main.py does: production create_app, with the MCP session manager run in the
    app lifespan (Starlette does not run a mounted app's own lifespan)."""
    gateway_mcp_app = create_gateway_mcp_app(container_provider=lambda: container)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with gateway_mcp_app.session_manager.run():
            yield

    return create_app(lifespan=lifespan, gateway_mcp_app=gateway_mcp_app, container_provider=lambda: container)


@pytest.fixture
def auth_headers() -> dict[str, str]:
    token = mint_managed_agent_token(
        settings.jwt_token_config,
        subject=USER_ID,
        client_id=CLIENT_ID,
        requested_scopes="mcp-proxy-ops",
        expires_in_seconds=3600,
        extra_claims={"preferred_username": "alice"},
    )
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": _MCP_ACCEPT}


def _pod_client(container: SimpleNamespace) -> TestClient:
    return TestClient(_make_pod(container), base_url="http://localhost")


def _post(client: TestClient, body: dict, headers: dict[str, str]) -> list[dict]:
    resp = client.post(_MCP_PATH, content=json.dumps(body).encode(), headers=headers)
    assert resp.status_code == 200, resp.text
    assert "mcp-session-id" not in resp.headers
    if resp.headers.get("content-type", "").startswith("application/json"):
        return [resp.json()]
    return _sse_messages(resp.text)


def _sse_messages(resp_text: str) -> list[dict]:
    """Every JSON-RPC message on an SSE response body, in order.

    A complete `data:` event carrying the final result proves the streaming response ran to completion — the
    guard against the capture middleware's receive replay cancelling the SSE stream before its result is written.
    """
    return [json.loads(line[len("data:") :].strip()) for line in resp_text.splitlines() if line.startswith("data:")]


def _initialize(client_name: str, *, url_elicitation: bool) -> dict:
    elicitation = ElicitationCapability(url=UrlElicitationCapability()) if url_elicitation else None
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": ClientCapabilities(elicitation=elicitation).model_dump(mode="json", exclude_none=True),
            "clientInfo": Implementation(name=client_name, version="1.0").model_dump(mode="json"),
        },
    }


def _execute_tool(request_id: int = 2, *, progress_token: str | None = None) -> dict:
    params: dict = {
        "name": "execute_tool",
        "arguments": {"tool_name": "tavily_search", "server_id": SERVER_ID, "arguments": {}},
    }
    if progress_token is not None:
        params["_meta"] = {"progressToken": progress_token}
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


def _tools_list() -> dict:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


def _initialize_on_a_then_call_on_b(auth_headers: dict[str, str], client_name: str, *, url_elicitation: bool) -> dict:
    redis = FakeServer()
    with _pod_client(_container_stub(redis, has_consent=False)) as pod_a:
        init_msgs = _post(pod_a, _initialize(client_name, url_elicitation=url_elicitation), auth_headers)
    assert "result" in init_msgs[-1], "initialize SSE body was truncated/cancelled"

    with _pod_client(_container_stub(redis, has_consent=False)) as pod_b:
        call_msgs = _post(pod_b, _execute_tool(), auth_headers)
    return call_msgs[-1]


def test_url_elicitation_capability_declared_on_one_pod_yields_32042_on_another(auth_headers):
    """A client that declared URL elicitation on pod A gets a -32042 error from pod B's consent gate."""
    msg = _initialize_on_a_then_call_on_b(auth_headers, "some-url-capable-client", url_elicitation=True)

    assert "error" in msg, msg
    assert msg["error"]["code"] == _URL_ELICITATION_REQUIRED
    assert "/consent/server?nonce=" in msg["error"]["data"]["elicitations"][0]["url"]


def test_claude_code_without_declared_capability_gets_fallback_on_another_pod(auth_headers):
    """Claude Desktop identifies as `claude-code` but declares no URL elicitation and hangs on -32042, so
    pod B must answer with the plain-text fallback CallToolResult — the name alone grants nothing."""
    msg = _initialize_on_a_then_call_on_b(auth_headers, "claude-code", url_elicitation=False)

    assert "result" in msg, msg
    assert msg["result"]["isError"] is True
    assert "/consent/server?nonce=" in msg["result"]["content"][0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2025-11-25", _MODERN_VERSION])
@pytest.mark.parametrize("token", ["tok-1", 0, None])
async def test_downstream_progress_notification_rides_post_sse_stream(
    auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch, version: str, token: str | int | None
) -> None:
    """In stateless mode a downstream progress notification reaches the client on the POST's own SSE stream,
    ahead of the tool result (the JSON-response path would drop it)."""
    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", version == _MODERN_VERSION)

    async with sdk_endpoint(progress=True) as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost") as pod:
                if version == _MODERN_VERSION:
                    body, headers = _modern_execute_tool(url_elicitation=False), _modern_headers(auth_headers)
                else:
                    body, headers = _execute_tool(), auth_headers
                meta = body["params"].setdefault("_meta", {})
                meta["traceparent"] = "00-11111111111111111111111111111111-2222222222222222-01"
                if token is not None:
                    meta["progressToken"] = token
                response = await pod.post(_MCP_PATH, json=body, headers=headers)
                assert response.status_code == 200
                msgs = (
                    [response.json()]
                    if response.headers.get("content-type", "").startswith("application/json")
                    else _sse_messages(response.text)
                )

    assert [m.get("method") for m in msgs[:-1]] == (["notifications/progress"] if token is not None else [])
    if token is not None:
        assert msgs[0]["params"]["progressToken"] == token
    assert msgs[-1]["result"]["content"][0]["text"] == "done"


def test_tools_list_served_without_session_affinity(auth_headers):
    """Stateless: a request carrying no Mcp-Session-Id is served by a pod that never saw an initialize for it
    (what happens when a load balancer routes to a different pod)."""
    with _pod_client(_container_stub(FakeServer(), has_consent=True)) as pod:
        msgs = _post(pod, _tools_list(), auth_headers)

    assert "result" in msgs[-1], "tools/list SSE body was truncated/cancelled"


def test_stale_session_id_is_served_not_404(auth_headers):
    """A client reconnecting with a session id from a since-reaped pod must be served, not rejected."""
    headers = {**auth_headers, "Mcp-Session-Id": "stale-session-from-another-pod"}
    with _pod_client(_container_stub(FakeServer(), has_consent=True)) as pod:
        msgs = _post(pod, _tools_list(), headers)

    assert "result" in msgs[-1], "stale-session SSE body was truncated/cancelled"


def test_modern_protocol_header_rejected_when_gate_off(auth_headers, monkeypatch):
    """With the kill switch off, a 2026-07-28 request to the gateway is rejected with -32022 before it
    reaches the MCP app, so clients fall back to 2025-11-25."""
    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", False)
    headers = {**auth_headers, "MCP-Protocol-Version": "2026-07-28"}
    with _pod_client(_container_stub(FakeServer(), has_consent=True)) as pod:
        resp = pod.post(_MCP_PATH, content=json.dumps(_tools_list()).encode(), headers=headers)

    assert resp.status_code == 400
    payload = resp.json()
    assert payload["id"] == 2
    assert payload["error"]["code"] == -32022
    assert payload["error"]["data"]["requested"] == "2026-07-28"


def test_handshake_protocol_header_passes_the_gate(auth_headers):
    """A handshake-era header is not gated; the request reaches the MCP app and is served."""
    headers = {**auth_headers, "MCP-Protocol-Version": "2025-11-25"}
    with _pod_client(_container_stub(FakeServer(), has_consent=True)) as pod:
        msgs = _post(pod, _tools_list(), headers)

    assert "result" in msgs[-1]


# --- 2026-07-28 modern era (kill switch on) -------------------------------------------------------
#
# A modern client sends no `initialize`: it carries the protocol version and its capabilities in the
# request `params._meta` envelope, matched by `MCP-Protocol-Version` / `MCP-Method` / `MCP-Name` headers,
# and answers an `InputRequiredResult` by retrying the same `tools/call` with `inputResponses` in `params`.


@pytest.fixture
def _modern_gate_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", True)


def _modern_headers(auth_headers: dict[str, str]) -> dict[str, str]:
    return {
        **auth_headers,
        "MCP-Protocol-Version": _MODERN_VERSION,
        "MCP-Method": "tools/call",
        "MCP-Name": "execute_tool",
    }


def _modern_meta(*, url_elicitation: bool) -> dict:
    elicitation = ElicitationCapability(url=UrlElicitationCapability()) if url_elicitation else None
    return {
        PROTOCOL_VERSION_META_KEY: _MODERN_VERSION,
        CLIENT_CAPABILITIES_META_KEY: ClientCapabilities(elicitation=elicitation).model_dump(
            mode="json", exclude_none=True
        ),
        CLIENT_INFO_META_KEY: Implementation(name="modern-client", version="1.0").model_dump(mode="json"),
    }


def _modern_post(client: TestClient, body: dict, headers: dict[str, str]) -> dict:
    """POST a modern request and return its final JSON-RPC message. The single-exchange modern path may
    answer with a plain JSON response or an SSE stream, so accept either."""
    resp = client.post(_MCP_PATH, content=json.dumps(body).encode(), headers=headers)
    assert resp.status_code == 200, resp.text
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        return _sse_messages(resp.text)[-1]
    return resp.json()


def _modern_execute_tool(*, url_elicitation: bool, input_responses: dict | None = None, request_id: int = 2) -> dict:
    params: dict = {
        "name": "execute_tool",
        "arguments": {"tool_name": "tavily_search", "server_id": SERVER_ID, "arguments": {}},
        "_meta": _modern_meta(url_elicitation=url_elicitation),
    }
    if input_responses is not None:
        params["inputResponses"] = input_responses
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


@pytest.mark.parametrize("include_client_info", [True, False])
def test_modern_first_round_returns_input_required_golden_shape(
    auth_headers: dict[str, str], _modern_gate_on: None, include_client_info: bool
) -> None:
    """Golden wire assertions on the raw first response: a URL-capable 2026-07-28 client gets an
    `input_required` result in URL mode, with neither `elicitationId` nor `requestState` on the wire."""
    redis = FakeServer()
    body = _modern_execute_tool(url_elicitation=True)
    if not include_client_info:
        body["params"]["_meta"].pop(CLIENT_INFO_META_KEY)
    with _pod_client(_container_stub(redis, has_consent=False)) as pod:
        msg = _modern_post(pod, body, _modern_headers(auth_headers))

    result = msg["result"]
    assert result["resultType"] == "input_required"
    request = result["inputRequests"][UrlElicitationInputKey.CONSENT]
    assert request["params"]["mode"] == "url"
    assert "/consent/server?nonce=" in request["params"]["url"]
    assert "elicitationId" not in request["params"]
    assert "requestState" not in result
    assert FakeRedis(server=redis).dbsize() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "downstream_method"),
    [
        ("execute_tool", {"tool_name": "tavily_search", "server_id": SERVER_ID, "arguments": {}}, "tools/call"),
        ("read_resource", {"server_id": SERVER_ID, "resource_uri": "test://doc"}, "resources/read"),
        ("get_prompt", {"server_id": SERVER_ID, "prompt_name": "greet", "arguments": {"name": "Ada"}}, "prompts/get"),
    ],
    ids=["tool", "resource", "prompt"],
)
@pytest.mark.parametrize(
    ("action", "grant_consent"),
    [
        ("accept", False),
        ("accept", True),
        ("decline", False),
        ("cancel", False),
        ("decline", True),
        ("cancel", True),
        (None, False),
    ],
)
async def test_modern_sdk_drives_authorization_to_terminal_result(
    auth_headers: dict[str, str],
    _modern_gate_on: None,
    action: Literal["accept", "decline", "cancel"] | None,
    grant_consent: bool,
    tool_name: str,
    arguments: dict[str, Any],
    downstream_method: str,
) -> None:
    """The real SDK dispatches one URL prompt and retries once; incapable clients do neither."""
    outgoing: list[dict[str, Any]] = []
    prompts: list[ElicitRequestParams] = []

    async def record_request(request: httpx2.Request) -> None:
        if request.method == "POST":
            outgoing.append(json.loads(await request.aread()))

    async with sdk_endpoint() as downstream:
        redis = FakeServer()
        container = _container_stub(redis, has_consent=False, downstream_transport=downstream)

        async def answer(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
            assert action is not None
            assert params.mode == "url"
            assert "/consent/server?nonce=" in params.url
            prompts.append(params)
            if grant_consent:
                container.consent_store.has_server_consent.return_value = True
            return ElicitResult(action=action)

        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://localhost",
                headers=auth_headers,
                event_hooks={"request": [record_request]},
            ) as http_client:
                async with Client(
                    streamable_http_client(f"http://localhost{_MCP_PATH}", http_client=http_client),
                    mode=_MODERN_VERSION,
                    elicitation_callback=answer if action is not None else None,
                ) as client:
                    assert client.protocol_version == _MODERN_VERSION
                    await client.list_tools()
                    result = await client.call_tool(tool_name, arguments)

    calls = [body for body in outgoing if body["method"] == "tools/call"]
    assert all(body["method"] != "initialize" for body in outgoing)
    assert len(calls) == (2 if action is not None else 1)
    assert all(body["params"]["name"] == tool_name for body in calls)
    assert calls[0]["params"]["arguments"] == arguments
    assert container.server_service.get_server_by_id.await_count == len(calls)
    assert len(prompts) == (1 if action is not None else 0)
    assert "inputResponses" not in calls[0]["params"]
    assert all("requestState" not in body["params"] for body in calls)
    if action is not None:
        assert calls[1]["params"]["inputResponses"][UrlElicitationInputKey.CONSENT]["action"] == action
        assert calls[0]["params"]["arguments"] == calls[1]["params"]["arguments"]
    executes = grant_consent and action == "accept"
    for method in ("tools/call", "resources/read", "prompts/get"):
        assert downstream.count(method) == int(executes and method == downstream_method)
    assert isinstance(result, CallToolResult)
    assert result.is_error is not executes
    if executes:
        if tool_name == "read_resource":
            assert isinstance(result.content[0], EmbeddedResource)
            assert result.content[0].resource.uri == arguments["resource_uri"]
            assert result.content[0].resource.text == "done"
        elif tool_name == "get_prompt":
            assert [block.text for block in result.content] == [
                f"Prompt 'greet' from github: 1 messages.\n{server_tools._PROMPT_ROLE_CONVENTION}",
                "[message 1: user]",
                "done",
            ]
            native_call = next(message for message in downstream.messages if message["method"] == "prompts/get")
            assert native_call["params"]["name"] == "greet"
            assert native_call["params"]["arguments"] == {"name": "Ada"}
        else:
            assert isinstance(result.content[0], TextContent)
            assert result.content[0].text == "done"
    elif action in {"decline", "cancel"}:
        assert "declined or cancelled" in result.content[0].text
    else:
        assert "/consent/server?nonce=" in result.content[0].text
    async with FakeAsyncRedis(server=redis, decode_responses=True) as redis_client:
        assert await redis_client.dbsize() == int(executes)
        assert await redis_client.get(f"{settings.redis_key_prefix}:mcp_era:{SERVER_ID}") == (
            _MODERN_VERSION if executes else None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_oauth", [True, False])
async def test_modern_sdk_prompts_once_per_check_through_consent_then_oauth(
    auth_headers: dict[str, str],
    _modern_gate_on: None,
    monkeypatch: pytest.MonkeyPatch,
    complete_oauth: bool,
) -> None:
    """First use of an OAuth-backed server: the consent prompt is answered, the retry then fails the OAuth
    check and gets its own URL prompt (not text). If the OAuth check still fails after its own prompt, the
    third round returns text, so the chain stops at three calls."""
    outgoing: list[dict[str, Any]] = []
    prompts: list[str] = []
    tokens = {"present": False}

    async def record_request(request: httpx2.Request) -> None:
        if request.method == "POST":
            outgoing.append(json.loads(await request.aread()))

    async def headers_or_reauth(*, additional_headers: dict[str, str], **_kwargs) -> dict[str, str]:
        if not tokens["present"]:
            raise UrlElicitationRequiredException(
                "authorize", auth_url="https://registry.example/oauth/authorize?state=s", server_name="github"
            )
        return dict(additional_headers)

    monkeypatch.setattr(server_tools, "build_authenticated_headers", headers_or_reauth)

    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=False, downstream_transport=downstream)

        async def answer(_ctx: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
            prompts.append(params.url)
            if "/consent/server?nonce=" in params.url:
                container.consent_store.has_server_consent.return_value = True
            elif complete_oauth:
                tokens["present"] = True
            return ElicitResult(action="accept")

        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://localhost",
                headers=auth_headers,
                event_hooks={"request": [record_request]},
            ) as http_client:
                async with Client(
                    streamable_http_client(f"http://localhost{_MCP_PATH}", http_client=http_client),
                    mode=_MODERN_VERSION,
                    elicitation_callback=answer,
                ) as client:
                    result = await client.call_tool(
                        "execute_tool", {"tool_name": "tavily_search", "server_id": SERVER_ID, "arguments": {}}
                    )

    calls = [body for body in outgoing if body["method"] == "tools/call"]
    assert len(prompts) == 2
    assert "/consent/server?nonce=" in prompts[0]
    assert prompts[1] == "https://registry.example/oauth/authorize?state=s"
    assert [set(body["params"].get("inputResponses", {})) for body in calls[:2]] == [
        set(),
        {UrlElicitationInputKey.CONSENT},
    ]
    assert len(calls) == 3
    assert downstream.count("tools/call") == int(complete_oauth)
    assert isinstance(result.content[0], TextContent)
    if complete_oauth:
        assert result.is_error is not True
        assert result.content[0].text == "done"
    else:
        assert set(calls[2]["params"]["inputResponses"]) == {UrlElicitationInputKey.AUTHORIZATION}
        assert result.is_error is True
        assert "https://registry.example/oauth/authorize?state=s" in result.content[0].text


def test_modern_no_url_capability_gets_fallback(auth_headers, _modern_gate_on):
    """A 2026-07-28 client that declares no `elicitation.url` gets the plain-text fallback, not input_required."""
    with _pod_client(_container_stub(FakeServer(), has_consent=False)) as pod:
        msg = _modern_post(pod, _modern_execute_tool(url_elicitation=False), _modern_headers(auth_headers))

    result = msg["result"]
    assert result.get("resultType") != "input_required"
    assert result["isError"] is True
    assert "/consent/server?nonce=" in result["content"][0]["text"]
    # The tool path keeps its model-directed wording; only native requests use neutral text.
    assert "Show the user this URL `" in result["content"][0]["text"]


def test_modern_retry_accept_without_consent_returns_url_text(auth_headers, _modern_gate_on):
    """The retry re-runs the consent check (no request_state is trusted). Consent is still missing, so the
    second round returns the URL text rather than prompting again — the server never loops."""
    container = _container_stub(FakeServer(), has_consent=False)
    with _pod_client(container) as pod:
        first = _modern_post(pod, _modern_execute_tool(url_elicitation=True), _modern_headers(auth_headers))
        assert first["result"]["resultType"] == "input_required"

        retry = _modern_execute_tool(
            url_elicitation=True,
            input_responses={UrlElicitationInputKey.CONSENT: {"action": "accept"}},
            request_id=3,
        )
        second = _modern_post(pod, retry, _modern_headers(auth_headers))

    result = second["result"]
    assert result.get("resultType") != "input_required"
    assert result["isError"] is True
    assert "/consent/server?nonce=" in result["content"][0]["text"]


async def test_modern_retry_accept_with_consent_reaches_downstream(auth_headers, _modern_gate_on):
    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=False, downstream_transport=downstream)
        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost") as pod:
                first = await pod.post(
                    _MCP_PATH, json=_modern_execute_tool(url_elicitation=True), headers=_modern_headers(auth_headers)
                )
                assert first.json()["result"]["resultType"] == "input_required"
                container.consent_store.has_server_consent.return_value = True
                retry = _modern_execute_tool(
                    url_elicitation=True,
                    input_responses={UrlElicitationInputKey.CONSENT: {"action": "accept"}},
                    request_id=3,
                )
                second = await pod.post(_MCP_PATH, json=retry, headers=_modern_headers(auth_headers))
                assert second.json()["result"]["content"][0]["text"] == "done"
        assert downstream.count("tools/call") == 1


def test_modern_request_rejected_when_gate_off(auth_headers, monkeypatch):
    """With the kill switch off a 2026-07-28 tools/call is rejected with -32022 before the MCP app, so the
    client renegotiates 2025-11-25 (companion to the handshake-era -32042 path above)."""
    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", False)
    body = _modern_execute_tool(url_elicitation=True)
    with _pod_client(_container_stub(FakeServer(), has_consent=False)) as pod:
        resp = pod.post(_MCP_PATH, content=json.dumps(body).encode(), headers=_modern_headers(auth_headers))

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32022


@asynccontextmanager
async def _sdk_client(
    container: SimpleNamespace,
    auth: dict[str, str],
    *,
    callback: ElicitationFnT | None = None,
    mode: str = "2026-07-28",
    outgoing: list[dict[str, Any]] | None = None,
) -> AsyncIterator[Client]:
    async def record(request: httpx2.Request) -> None:
        if outgoing is not None and request.method == "POST":
            outgoing.append(json.loads(await request.aread()))

    app = _make_pod(container)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://localhost",
            headers=auth,
            event_hooks={"request": [record]},
        ) as http:
            async with Client(
                streamable_http_client(f"http://localhost{_MCP_PATH}", http_client=http),
                mode=mode,
                elicitation_callback=callback,
            ) as client:
                yield client


@pytest.mark.parametrize(
    "action,grant",
    [
        ("accept", True),
        ("accept", False),
        ("decline", False),
        ("cancel", False),
        ("decline", True),
        ("cancel", True),
        (None, False),
    ],
)
async def test_agent_sdk_authorization_rounds(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    _modern_gate_on: None,
    action: Literal["accept", "decline", "cancel"] | None,
    grant: bool,
) -> None:
    from registry.mcpgw.tools import agent as agent_tools
    from tests.unit.mcpgw.test_agent import _make_agent, _result_with_message

    container = _container_stub(FakeServer(), has_consent=False)
    container.consent_store.has_agent_consent.return_value = False
    container.a2a_client_registry.get_client = AsyncMock(return_value=MagicMock())
    container.acl_service.get_accessible_resource_ids.return_value = {SERVER_ID}
    model = MagicMock()
    model.find_one = AsyncMock(return_value=_make_agent(SERVER_ID))
    monkeypatch.setattr(agent_tools, "A2AAgent", model)
    invoke = AsyncMock(return_value=_result_with_message("agent-done"))
    monkeypatch.setattr(agent_tools, "call_a2a", invoke)
    prompts: list[ElicitRequestParams] = []
    outgoing: list[dict[str, Any]] = []

    async def answer(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
        assert action is not None
        assert params.mode == "url" and "/consent/agent?nonce=" in params.url
        prompts.append(params)
        if grant:
            container.consent_store.has_agent_consent.return_value = True
        return ElicitResult(action=action)

    async with _sdk_client(container, auth_headers, callback=answer if action else None, outgoing=outgoing) as client:
        result = await client.call_tool(
            "execute_agent", {"agent_id": SERVER_ID, "message": {"parts": [{"kind": "text", "text": "do task"}]}}
        )
    assert isinstance(result, CallToolResult)
    executes = action == "accept" and grant
    assert result.is_error is not executes
    assert invoke.await_count == int(executes)
    assert len(prompts) == int(action is not None)
    calls = [message for message in outgoing if message["method"] == "tools/call"]
    assert len(calls) == (2 if action else 1)
    assert container.pending_consent_store.save.await_count == (2 if action == "accept" and not grant else 1)
    assert isinstance(result.content[0], TextContent)
    if action in {"decline", "cancel"}:
        assert "declined or cancelled" in result.content[0].text
    if executes:
        assert "agent-done" in result.content[0].text
    assert all("requestState" not in call["params"] for call in calls)


@pytest.mark.parametrize("via_401", [False, True])
@pytest.mark.parametrize("action,grant", [("accept", True), ("accept", False), ("decline", True), ("cancel", True)])
async def test_oauth_sdk_authorization_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    _modern_gate_on: None,
    via_401: bool,
    action: Literal["accept", "decline", "cancel"],
    grant: bool,
) -> None:
    from registry.utils.mcp_headers import build_authenticated_headers

    # Exercise production header construction, OAuth exception mapping, and recovery.
    # Only the external OAuth service and HTTP target are boundary stand-ins.
    monkeypatch.setattr(server_tools, "build_authenticated_headers", build_authenticated_headers)
    authorized = via_401
    prompts: list[ElicitRequestParams] = []
    get_tokens = AsyncMock()

    async def tokens(**kwargs: Any) -> tuple[str | None, str | None, str | None]:
        return ("test-token", None, None) if authorized else (None, "https://login.example/authorize", None)

    get_tokens.side_effect = tokens

    async def recover(*args: Any, **kwargs: Any) -> None:
        nonlocal authorized
        authorized = False

    async with sdk_endpoint(result=CallToolResult(content=[TextContent(type="text", text="oauth-done")])) as downstream:
        if via_401:
            downstream.failure_method = "tools/list"
            downstream.fail_once = True
            downstream.challenge = 'Bearer resource_metadata="https://downstream.example/metadata"'
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        target = _server_doc()
        target.mcp_auth_mode = server_tools.McpAuthMode.OAUTH
        target.config["requiresOAuth"] = True
        container.server_service.get_server_by_id.return_value = target
        container.oauth_service.get_valid_access_token = get_tokens
        container.oauth_service.recover_from_unauthorized = AsyncMock(side_effect=recover)

        async def answer(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
            nonlocal authorized
            assert params.mode == "url" and params.url == "https://login.example/authorize"
            prompts.append(params)
            if grant:
                authorized = True
            return ElicitResult(action=action)

        async with _sdk_client(container, auth_headers, callback=answer) as client:
            result = await client.call_tool(
                "execute_tool", {"server_id": SERVER_ID, "tool_name": "search", "arguments": {}}
            )
        executes = action == "accept" and grant
        assert isinstance(result, CallToolResult)
        assert result.is_error is not executes
        assert len(prompts) == 1
        assert downstream.count("tools/call") == int(executes)
        assert all(h["authorization"] == "Bearer test-token" for h in downstream.headers)
        assert get_tokens.await_count == (int(via_401) + 1 + int(action == "accept"))
        assert container.oauth_service.recover_from_unauthorized.await_count == int(via_401)
        if via_401:
            assert container.oauth_service.recover_from_unauthorized.await_args.kwargs["is_retry"] is False
            assert (
                "downstream.example/metadata"
                in container.oauth_service.recover_from_unauthorized.await_args.kwargs["www_authenticate"]
            )
        assert isinstance(result.content[0], TextContent)
        if executes:
            assert result.content[0].text == "oauth-done"
        elif action == "accept":
            assert "https://login.example/authorize" in result.content[0].text
        else:
            assert "declined or cancelled" in result.content[0].text
        assert all(
            not set(UrlElicitationInputKey) & set(send["params"].get("inputResponses", {}))
            for send in downstream.messages
            if send["method"] == "tools/call"
        )


async def test_sdk_auto_with_gate_off_negotiates_legacy_and_elicits(
    monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    from mcp.shared.exceptions import MCPError

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", False)
    container = _container_stub(FakeServer(), has_consent=False)
    outgoing: list[dict[str, Any]] = []

    async def answer(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
        return ElicitResult(action="accept")

    async with _sdk_client(container, auth_headers, callback=answer, mode="auto", outgoing=outgoing) as client:
        assert client.protocol_version == "2025-11-25"
        with pytest.raises(MCPError) as error:
            await client.call_tool("execute_tool", {"server_id": SERVER_ID, "tool_name": "search", "arguments": {}})
        assert error.value.code == -32042
    assert [call["method"] for call in outgoing][:2] == ["server/discover", "initialize"]
    container.consent_store.has_server_consent.assert_awaited_once()


@pytest.mark.parametrize("version", ["2025-11-25", _MODERN_VERSION])
@pytest.mark.parametrize("kind", ["resource", "template", "prompt"])
async def test_resource_and_prompt_public_tools_reach_sdk_downstream(
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    kind: str,
) -> None:
    """Drive registered wrappers, real renderers and native downstream requests over the mounted app."""
    from registry.mcpgw.tools.types import get_meta_field

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", version == _MODERN_VERSION)
    resource_action = AsyncMock(side_effect=["first document", "second document"])
    prompt_action = AsyncMock(side_effect=["Hello Ada", "Hello again Ada"])
    tool = "get_prompt" if kind == "prompt" else "read_resource"
    arguments = {"server_id": SERVER_ID}
    if kind == "prompt":
        arguments.update(prompt_name="greet", arguments={"name": "Ada"})
        method = "prompts/get"
    else:
        arguments["resource_uri"] = "test://doc/42" if kind == "template" else "test://doc"
        method = "resources/read"
    async with sdk_endpoint(resource_action=resource_action, prompt_action=prompt_action) as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost") as pod:
                for index in range(2):
                    params = {"name": tool, "arguments": arguments}
                    headers = dict(auth_headers)
                    if version == _MODERN_VERSION:
                        params["_meta"] = _modern_meta(url_elicitation=False)
                        headers = {**_modern_headers(auth_headers), "MCP-Name": tool}
                    response = await pod.post(
                        _MCP_PATH,
                        headers=headers,
                        json={"jsonrpc": "2.0", "id": index + 1, "method": "tools/call", "params": params},
                    )
                    assert response.status_code == 200, response.text
                    message = (
                        response.json()
                        if response.headers.get("content-type", "").startswith("application/json")
                        else _sse_messages(response.text)[-1]
                    )
                    result = message["result"]
                    assert not result.get("isError", False)
                    assert result.get("structuredContent") is None
                    # The downstream's serverInfo stamp is never forwarded: only a modern-era gateway response
                    # carries one, and it is the gateway's own.
                    meta = dict(result["_meta"])
                    stamp = meta.pop("io.modelcontextprotocol/serverInfo", None)
                    assert meta == get_meta_field(True, SERVER_ID, "/github")
                    assert (stamp is not None) == (version == _MODERN_VERSION)
                    assert stamp is None or stamp["name"] != "test-downstream"
                    if kind == "prompt":
                        assert result["content"] == [
                            {
                                "type": "text",
                                "text": f"Prompt 'greet' from github: 1 messages.\n{server_tools._PROMPT_ROLE_CONVENTION}",
                            },
                            {"type": "text", "text": "[message 1: user]"},
                            {"type": "text", "text": ["Hello Ada", "Hello again Ada"][index]},
                        ]
                    else:
                        assert len(result["content"]) == 1
                        content = result["content"][0]
                        assert content["type"] == "resource"
                        assert content["resource"]["uri"] == arguments["resource_uri"]
                        assert content["resource"]["text"] == ["first document", "second document"][index]
                        assert content["resource"]["mimeType"] == "text/plain"
                    assert downstream.count(method) == index + 1
        assert downstream.count("tools/list") == 0
        sent = [m["params"] for m in downstream.messages if m["method"] == method]
        if kind == "prompt":
            assert all(m["name"] == "greet" and m["arguments"] == {"name": "Ada"} for m in sent)
        else:
            assert all(m["uri"] == arguments["resource_uri"] for m in sent)
        container.server_service.get_server_by_id.assert_awaited_with(SERVER_ID)


@pytest.mark.parametrize("modern", [False, True])
async def test_returned_link_native_read_and_consent_retry(
    modern: bool,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.types import ResourceLink

    from registry.mcpgw.tools.types import get_meta_field

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", modern)
    uri = "test://doc/42"
    link = ResourceLink(type="resource_link", uri=uri, name="doc")
    outgoing = []
    async with sdk_endpoint(result=CallToolResult(content=[link])) as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)

        async def consent(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
            assert downstream.count("resources/read") == 0
            container.consent_store.has_server_consent.return_value = True
            return ElicitResult(action="accept")

        async with _sdk_client(container, auth_headers, callback=consent, mode="auto", outgoing=outgoing) as client:
            assert client.protocol_version == (_MODERN_VERSION if modern else "2025-11-25")
            tool = await client.call_tool(
                "execute_tool", {"server_id": SERVER_ID, "tool_name": "search", "arguments": {}}
            )
            returned = tool.content[0]
            assert isinstance(returned, ResourceLink)
            assert returned.uri == f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc%2F42"
            container.consent_store.has_server_consent.return_value = not modern
            read = await client.read_resource(returned.uri)
            assert [(item.uri, item.text) for item in read.contents] == [(uri, "42")]
            assert get_meta_field(True, SERVER_ID, "/github").items() <= read.meta.items()
            requests = [req["params"] for req in outgoing if req["method"] == "resources/read"]
            assert len(requests) == (2 if modern else 1)
            if modern:
                assert requests[1]["inputResponses"][UrlElicitationInputKey.CONSENT]["action"] == "accept"
        assert [r["params"]["uri"] for r in downstream.messages if r["method"] == "resources/read"] == [uri]


@pytest.mark.parametrize("version", ["2025-11-25", _MODERN_VERSION])
@pytest.mark.parametrize("tool", ["execute_tool", "read_resource", "get_prompt"])
async def test_disabled_server_refused_by_all_public_tools(
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    tool: str,
) -> None:
    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", version == _MODERN_VERSION)
    if tool == "execute_tool":
        arguments: dict[str, Any] = {"server_id": SERVER_ID, "tool_name": "search", "arguments": {}}
    elif tool == "read_resource":
        arguments = {"server_id": SERVER_ID, "resource_uri": "test://doc"}
    else:
        arguments = {"server_id": SERVER_ID, "prompt_name": "greet", "arguments": {"name": "Ada"}}

    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        container.server_service.get_server_by_id.return_value = _server_doc(enabled=False)
        app = _make_pod(container)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost") as pod:
                params: dict[str, Any] = {"name": tool, "arguments": arguments}
                headers = dict(auth_headers)
                if version == _MODERN_VERSION:
                    params["_meta"] = _modern_meta(url_elicitation=False)
                    headers = {**_modern_headers(auth_headers), "MCP-Name": tool}
                response = await pod.post(
                    _MCP_PATH,
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                )
                assert response.status_code == 200, response.text
                message = (
                    response.json()
                    if response.headers.get("content-type", "").startswith("application/json")
                    else _sse_messages(response.text)[-1]
                )
                result = message["result"]
                assert result.get("isError") is True
                assert "currently disabled" in result["content"][0]["text"]
        assert downstream.count("tools/call") == 0
        assert downstream.count("resources/read") == 0
        assert downstream.count("prompts/get") == 0


@pytest.mark.parametrize(
    "gate,code",
    [("stale", -32602), ("denied", -32602), ("disabled", -32602), ("consent", -32042), ("fallback", -32603)],
)
async def test_native_read_access_errors(
    gate: str, code: int, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp.shared.exceptions import MCPError

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", False)
    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=False, downstream_transport=downstream)
        if gate == "stale":
            container.server_service.get_server_by_id.return_value = None
        elif gate == "denied":
            container.acl_service.get_accessible_resource_ids.return_value = set()
        elif gate == "disabled":
            container.server_service.get_server_by_id.return_value = _server_doc(enabled=False)

        async def consent(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
            return ElicitResult(action="accept")

        async with _sdk_client(
            container, auth_headers, mode="auto", callback=consent if gate == "consent" else None
        ) as client:
            with pytest.raises(MCPError) as caught:
                await client.read_resource(f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc")
            assert caught.value.code == code
            if gate in ("consent", "fallback"):
                # Native errors may be shown to a person: neutral wording with a bare URL.
                assert "Approve it in a browser, then retry the request: http" in caught.value.message
                assert "Show the user" not in caught.value.message
                assert "`" not in caught.value.message
            if gate == "fallback":
                assert "/consent/server?nonce=" in caught.value.message
        assert downstream.count("resources/read") == 0


@pytest.mark.parametrize("scenario", ["protocol_error", "legacy_input", "modern_input"])
async def test_native_read_downstream_protocol_outcomes(
    scenario: str, auth_headers: dict[str, str], _modern_gate_on: None
) -> None:
    from mcp.server.context import ServerRequestContext
    from mcp.server.mcpserver import MCPServer
    from mcp.shared.exceptions import MCPError
    from mcp.types import InputRequiredResult, ReadResourceRequestParams

    server = MCPServer("resource-provider")

    async def read(ctx: ServerRequestContext, params: ReadResourceRequestParams) -> InputRequiredResult:
        if scenario == "protocol_error":
            raise MCPError(-32081, "Document is archived", {"revision": 2})
        if scenario == "legacy_input":
            raise MCPError(-32042, "Authorization required")
        return InputRequiredResult(request_state="pending")

    server._lowlevel_server.add_request_handler("resources/read", ReadResourceRequestParams, read)
    async with sdk_endpoint(server_override=server) as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        async with _sdk_client(container, auth_headers) as client:
            with pytest.raises(MCPError) as caught:
                await client.read_resource(f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc")
            if scenario == "protocol_error":
                assert (caught.value.code, caught.value.message, caught.value.data) == (
                    -32081,
                    "Document is archived",
                    {"revision": 2},
                )
            else:
                assert caught.value.code == -32603
                assert "interactive input" in caught.value.message
        assert downstream.count("resources/read") == 1


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("url_capable", [True, False])
async def test_native_read_oauth_reauth_and_retry(
    modern: bool,
    url_capable: bool,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.parse import urlencode

    from mcp.shared.exceptions import MCPError
    from mcp.types import InputRequiredResult

    from registry.utils.mcp_headers import build_authenticated_headers
    from registry_pkgs.oauth.flow_state_manager import FlowStateManager

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", modern)
    monkeypatch.setattr(server_tools, "build_authenticated_headers", build_authenticated_headers)
    state = FlowStateManager.encode_state(flow_id="test-flow", state_metadata={"client_name": "test"})
    login_url = f"https://login.example/authorize?{urlencode({'state': state})}"
    has_token = False

    async def tokens(**kwargs: Any) -> tuple[str | None, str | None, None]:
        return ("test-token", None, None) if has_token else (None, login_url, None)

    async def callback(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
        pytest.fail("Expected wire-level response before retry")

    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        target = _server_doc()
        target.mcp_auth_mode = server_tools.McpAuthMode.OAUTH
        target.config["requiresOAuth"] = True
        container.server_service.get_server_by_id.return_value = target
        container.oauth_service.get_valid_access_token = AsyncMock(side_effect=tokens)
        gateway_uri = f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc%2F42"

        async with _sdk_client(
            container, auth_headers, callback=callback if url_capable else None, mode="auto"
        ) as client:
            retry: dict[str, Any] = {}
            if modern and url_capable:
                paused = await client.session.read_resource(gateway_uri, allow_input_required=True)
                assert isinstance(paused, InputRequiredResult)
                assert login_url == paused.input_requests[UrlElicitationInputKey.AUTHORIZATION].params.url
                retry = {
                    "input_responses": {UrlElicitationInputKey.AUTHORIZATION: ElicitResult(action="accept")},
                    "request_state": paused.request_state,
                }
            else:
                with pytest.raises(MCPError) as caught:
                    await client.session.read_resource(gateway_uri, allow_input_required=True)
                assert caught.value.code == (-32042 if url_capable else -32603)
                assert caught.value.message.endswith(f"Authorize it in a browser, then retry the request: {login_url}")
                assert "Show the user" not in caught.value.message
                if url_capable:
                    assert caught.value.data["elicitations"][0]["url"] == login_url
            assert downstream.count("resources/read") == 0

            has_token = True
            read = await client.session.read_resource(gateway_uri, **retry)
            assert [(item.uri, item.text) for item in read.contents] == [("test://doc/42", "42")]
        assert downstream.count("resources/read") == 1


@pytest.mark.parametrize("modern", [False, True])
async def test_native_prompts_list_and_get_end_to_end(
    modern: bool,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from registry.mcpgw.tools.types import ProxyingMetaKey
    from registry.services.server_service import PromptCatalogServer

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", modern)
    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        container.server_service.list_prompt_catalog = AsyncMock(
            return_value=[
                PromptCatalogServer(
                    server_id=SERVER_ID,
                    server_name="GitHub",
                    normalized_server_name="github",
                    prompts=[
                        {
                            "name": "greet",
                            "description": "Greet a user",
                            "arguments": [{"name": "name", "description": "User name", "required": True}],
                        }
                    ],
                )
            ]
        )

        async with _sdk_client(container, auth_headers, mode="auto") as client:
            listed = await client.list_prompts()
            assert len(listed.prompts) == 1
            prompt = listed.prompts[0]
            assert prompt.name == "github__greet"
            assert prompt.title == "greet"
            assert prompt.description == "[GitHub] Greet a user"
            assert listed.next_cursor is None

            result = await client.get_prompt("github__greet", {"name": "Ada"})
            assert result.messages
            assert result.messages[0].role == "user"
            assert result.messages[0].content.text == "done"
            assert result.meta[ProxyingMetaKey.SERVER_ID] == SERVER_ID
            assert result.meta[ProxyingMetaKey.SERVER_PATH] == "/github"
        assert downstream.count("prompts/get") == 1
        native_call = next(message for message in downstream.messages if message["method"] == "prompts/get")
        assert native_call["params"]["name"] == "greet"
        assert native_call["params"]["arguments"] == {"name": "Ada"}


@pytest.mark.parametrize("modern", [False, True])
async def test_native_prompts_get_refuses_disabled_server_after_catalog_load(
    modern: bool,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.shared.exceptions import MCPError

    from registry.services.server_service import PromptCatalogServer

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", modern)
    async with sdk_endpoint() as downstream:
        container = _container_stub(FakeServer(), has_consent=True, downstream_transport=downstream)
        container.server_service.list_prompt_catalog = AsyncMock(
            return_value=[
                PromptCatalogServer(
                    server_id=SERVER_ID,
                    server_name="GitHub",
                    normalized_server_name="github",
                    prompts=[{"name": "greet", "description": "Greet a user"}],
                )
            ]
        )
        container.server_service.get_server_by_id.return_value = _server_doc(enabled=False)

        async with _sdk_client(container, auth_headers, mode="auto") as client:
            with pytest.raises(MCPError) as caught:
                await client.get_prompt("github__greet", {"name": "Ada"})
            assert caught.value.code == -32602
            assert "currently disabled" in caught.value.message
        assert downstream.count("prompts/get") == 0


@pytest.mark.parametrize("modern", [False, True])
async def test_native_prompt_consent_retry_rewrites_link_and_reads_natively(
    modern: bool,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.server.context import ServerRequestContext
    from mcp.server.mcpserver import MCPServer
    from mcp.shared.exceptions import MCPError
    from mcp.types import (
        GetPromptRequestParams,
        GetPromptResult,
        InputRequiredResult,
        PromptMessage,
        ReadResourceRequestParams,
        ReadResourceResult,
        ResourceLink,
        TextContent,
        TextResourceContents,
    )

    from registry.mcpgw.tools.types import ProxyingMetaKey
    from registry.services.server_service import PromptCatalogServer

    monkeypatch.setattr(settings, "mcpgw_modern_protocol_enabled", modern)

    downstream_server = MCPServer("prompt-and-resource-provider")

    async def handle_get_prompt(_ctx: ServerRequestContext, params: GetPromptRequestParams) -> GetPromptResult:
        return GetPromptResult(
            description="Review prompt",
            messages=[
                PromptMessage(
                    role="user",
                    content=TextContent(type="text", text=f"Review {(params.arguments or {}).get('pr', '')}"),
                ),
                PromptMessage(
                    role="assistant",
                    content=ResourceLink(type="resource_link", name="Diff", uri="demo://doc/42"),
                ),
            ],
            _meta={"app": "kept", "io.mcp/private": "strip"},
        )

    async def handle_read_resource(_ctx: ServerRequestContext, params: ReadResourceRequestParams) -> ReadResourceResult:
        return ReadResourceResult(
            contents=[TextResourceContents(uri=str(params.uri), mimeType="text/plain", text="doc-42-body")]
        )

    downstream_server._lowlevel_server.add_request_handler("prompts/get", GetPromptRequestParams, handle_get_prompt)
    downstream_server._lowlevel_server.add_request_handler(
        "resources/read", ReadResourceRequestParams, handle_read_resource
    )

    async def callback(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
        pytest.fail("Expected wire-level response before retry")

    async with sdk_endpoint(server_override=downstream_server) as downstream:
        container = _container_stub(FakeServer(), has_consent=False, downstream_transport=downstream)
        container.server_service.list_prompt_catalog = AsyncMock(
            return_value=[
                PromptCatalogServer(
                    server_id=SERVER_ID,
                    server_name="GitHub",
                    normalized_server_name="github",
                    prompts=[{"name": "code.review", "description": "Review PR", "arguments": [{"name": "pr"}]}],
                )
            ]
        )

        async with _sdk_client(container, auth_headers, callback=callback, mode="auto") as client:
            # 1. prompts/list succeeds without consent.
            listed = await client.list_prompts()
            assert [p.name for p in listed.prompts] == ["github__code_review"]

            # 2. prompts/get without consent elicits per protocol era and makes zero downstream calls.
            retry: dict[str, Any] = {}
            if modern:
                paused = await client.session.get_prompt("github__code_review", {"pr": "42"}, allow_input_required=True)
                assert isinstance(paused, InputRequiredResult)
                assert "/consent/server?nonce=" in paused.input_requests[UrlElicitationInputKey.CONSENT].params.url
                retry = {
                    "input_responses": {UrlElicitationInputKey.CONSENT: ElicitResult(action="accept")},
                    "request_state": paused.request_state,
                }
            else:
                with pytest.raises(MCPError) as caught:
                    await client.session.get_prompt("github__code_review", {"pr": "42"}, allow_input_required=True)
                assert caught.value.code == -32042
                assert "/consent/server?nonce=" in caught.value.data["elicitations"][0]["url"]
                assert "Approve it in a browser, then retry the request: http" in caught.value.message
            assert downstream.count("prompts/get") == 0

            # 3. Grant consent and retry: roles preserved, ResourceLink rewritten, _meta filtered+merged.
            container.consent_store.has_server_consent.return_value = True
            prompt_result = await client.session.get_prompt("github__code_review", {"pr": "42"}, **retry)
            assert [m.role for m in prompt_result.messages] == ["user", "assistant"]
            assert prompt_result.messages[0].content.text == "Review 42"
            link = prompt_result.messages[1].content
            assert isinstance(link, ResourceLink)
            assert link.uri == f"jarvis://server/{SERVER_ID}/resource?uri=demo%3A%2F%2Fdoc%2F42"
            assert prompt_result.meta["app"] == "kept"
            assert "io.mcp/private" not in prompt_result.meta
            assert prompt_result.meta[ProxyingMetaKey.SERVER_ID] == SERVER_ID

            # 4. AS-2077 combo: read the rewritten ResourceLink directly via native resources/read.
            read_result = await client.session.read_resource(link.uri)
            assert [(item.uri, item.text) for item in read_result.contents] == [("demo://doc/42", "doc-42-body")]

        assert downstream.count("prompts/get") == 1
        assert downstream.count("resources/read") == 1

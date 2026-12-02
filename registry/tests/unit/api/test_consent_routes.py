from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from registry.api.v1.mcp.consent_routes import router
from registry.auth.dependencies import get_current_user
from registry.core.config import settings
from registry.deps import (
    get_consent_store,
    get_mcp_service,
    get_oauth_state_store,
    get_pending_consent_store,
    get_server_service,
)
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.models.extended_mcp_server import McpAuthMode

USER_ID = "507f1f77bcf86cd799439011"


def _session_user() -> dict:
    return {
        "user_id": USER_ID,
        "username": "alice",
        "groups": [],
        "scopes": [],
        "auth_method": "traditional",
        "provider": "local",
        "auth_source": "jwt_session_auth",
        "client_id": settings.registry_app_name,
    }


def _build_client(pending_consent_store: Mock, client_metadata: dict | None = None) -> TestClient:
    store_mock = Mock(spec=DownstreamOAuthStoreProtocol)
    store_mock.get_client.return_value = client_metadata or {
        "client_id": "ext-client",
        "client_name": "External App",
        "client_uri": "https://client.example.com",
        "registered_at": 1_700_000_000,
        "ip_address": "127.0.0.1",
    }

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_oauth_state_store] = lambda: store_mock
    app.dependency_overrides[get_pending_consent_store] = lambda: pending_consent_store
    app.dependency_overrides[get_current_user] = _session_user
    return TestClient(app)


def _downstream_error_payload(user_id: str = USER_ID) -> dict:
    return {
        "flow_type": "downstream_error",
        "user_id": user_id,
        "server_path": "github",
        "redirect_uri": "http://localhost:33418/callback?existing=1",
        "error": "invalid_client",
        "error_description": "unknown client_id",
        "client_state": "state-1",
    }


def test_downstream_consent_context_includes_redirect_uri(pending_consent_store: Mock) -> None:
    pending_consent_store.pending["nonce-redirect"] = {
        "user_id": USER_ID,
        "server_path": "github",
        "response_type": "code",
        "client_id": "ext-client",
        "redirect_uri": "https://client.example.com/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
        "state": "some-state",
    }

    client = _build_client(pending_consent_store)
    response = client.get("/mcp/consent/downstream", params={"nonce": "nonce-redirect"})

    assert response.status_code == 200
    data = response.json()
    assert data["redirect_uri"] == "https://client.example.com/callback"
    assert data["client_name"] == "External App"
    assert data["scopes"] == [
        {
            "name": "mcp-proxy-ops",
            "description": "Act on your behalf to connect to and call tools on your registered MCP servers.",
        }
    ]


def test_downstream_consent_context_returns_null_redirect_uri_for_device_flow(pending_consent_store: Mock) -> None:
    pending_consent_store.pending["nonce-device"] = {
        "flow_type": "device",
        "user_id": USER_ID,
        "client_id": "ext-client",
        "server_path": "github",
        "device_code": "dev-code-1",
    }

    client = _build_client(pending_consent_store)
    response = client.get("/mcp/consent/downstream", params={"nonce": "nonce-device"})

    assert response.status_code == 200
    data = response.json()
    assert data["redirect_uri"] is None
    assert data["client_name"] == "External App"


def test_downstream_error_consent_context_and_approval_are_one_shot(pending_consent_store: Mock) -> None:
    pending_consent_store.pending["error-nonce"] = _downstream_error_payload()
    client = _build_client(pending_consent_store)

    context_response = client.get("/mcp/consent/downstream-error", params={"nonce": "error-nonce"})
    approve_response = client.post("/mcp/consent/downstream-error", json={"nonce": "error-nonce"})
    replay_response = client.post("/mcp/consent/downstream-error", json={"nonce": "error-nonce"})

    assert context_response.status_code == 200
    assert context_response.json()["redirect_uri"] == "http://localhost:33418/callback?existing=1"
    assert approve_response.status_code == 200
    query = parse_qs(urlsplit(approve_response.json()["redirect_url"]).query)
    assert query == {
        "existing": ["1"],
        "error": ["invalid_client"],
        "error_description": ["unknown client_id"],
        "state": ["state-1"],
    }
    assert replay_response.status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/mcp/consent/downstream-error"),
        ("POST", "/mcp/consent/downstream-error"),
        ("POST", "/mcp/consent/downstream-error/deny"),
    ],
)
def test_downstream_error_consent_wrong_user_does_not_consume_nonce(
    method: str, path: str, pending_consent_store: Mock
) -> None:
    pending_consent_store.pending["owned-nonce"] = _downstream_error_payload(user_id="other-user")
    client = _build_client(pending_consent_store)

    if method == "GET":
        response = client.get(path, params={"nonce": "owned-nonce"})
    else:
        response = client.post(path, json={"nonce": "owned-nonce"})

    assert response.status_code == 404
    assert pending_consent_store.pending.get("owned-nonce") is not None


def test_downstream_error_consent_deny_never_returns_redirect_uri(pending_consent_store: Mock) -> None:
    pending_consent_store.pending["deny-nonce"] = _downstream_error_payload()
    client = _build_client(pending_consent_store)

    response = client.post("/mcp/consent/downstream-error/deny", json={"nonce": "deny-nonce"})
    replay_response = client.post("/mcp/consent/downstream-error/deny", json={"nonce": "deny-nonce"})

    assert response.status_code == 200
    assert response.json() == {"status": "denied"}
    assert "redirect" not in response.text
    assert pending_consent_store.pending.get("deny-nonce") is None
    assert replay_response.status_code == 404


def test_regular_and_error_consent_routes_reject_other_payload_type_without_consuming(
    pending_consent_store: Mock,
) -> None:
    pending_consent_store.pending["error-nonce"] = _downstream_error_payload()
    pending_consent_store.pending["regular-nonce"] = {
        "user_id": USER_ID,
        "server_path": "github",
        "client_id": "ext-client",
        "redirect_uri": "http://localhost:33418/callback",
    }
    client = _build_client(pending_consent_store)

    regular_response = client.get("/mcp/consent/downstream", params={"nonce": "error-nonce"})
    error_response = client.get("/mcp/consent/downstream-error", params={"nonce": "regular-nonce"})

    assert regular_response.status_code == 404
    assert error_response.status_code == 404
    assert pending_consent_store.pending.get("error-nonce") is not None
    assert pending_consent_store.pending.get("regular-nonce") is not None


def _build_server_consent_client(
    pending_consent_store: Mock,
    *,
    server: SimpleNamespace | None,
    oauth_result: tuple[str | None, str | None, str | None] = (None, None, None),
) -> tuple[TestClient, AsyncMock]:
    client = _build_client(pending_consent_store)
    consent_store = Mock()
    consent_store.grant_server_consent = AsyncMock(return_value=True)
    server_service = Mock()
    server_service.get_server_by_path = AsyncMock(return_value=server)
    get_valid_access_token = AsyncMock(return_value=oauth_result)
    mcp_service = SimpleNamespace(oauth_service=SimpleNamespace(get_valid_access_token=get_valid_access_token))

    client.app.dependency_overrides[get_consent_store] = lambda: consent_store
    client.app.dependency_overrides[get_server_service] = lambda: server_service
    client.app.dependency_overrides[get_mcp_service] = lambda: mcp_service
    return client, get_valid_access_token


def test_approve_server_consent_chains_downstream_oauth_redirect_when_token_missing(
    pending_consent_store: Mock,
) -> None:
    pending_consent_store.pending["nonce-oauth"] = {
        "flow": "server",
        "user_id": USER_ID,
        "client_id": "ext-client",
        "server_path": "/rag-api",
        "elicitation_id": "elicit-1",
        "client_branding": "vscode",
    }
    server = SimpleNamespace(path="/rag-api", serverName="rag-api", mcp_auth_mode=McpAuthMode.OAUTH)
    oauth_url = "https://accounts.google.com/o/oauth2/v2/auth?state=abc"
    client, get_token = _build_server_consent_client(
        pending_consent_store,
        server=server,
        oauth_result=(None, oauth_url, None),
    )

    response = client.post("/mcp/consent/server", json={"nonce": "nonce-oauth"})

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "client_branding": "vscode",
        "redirect_url": oauth_url,
    }
    get_token.assert_awaited_once_with(
        user_id=USER_ID,
        server=server,
        state_metadata={"client_branding": "vscode"},
        interactive=True,
    )


def test_approve_server_consent_omits_redirect_when_oauth_token_already_valid(
    pending_consent_store: Mock,
) -> None:
    pending_consent_store.pending["nonce-ready"] = {
        "flow": "server",
        "user_id": USER_ID,
        "client_id": "ext-client",
        "server_path": "/rag-api",
    }
    server = SimpleNamespace(path="/rag-api", serverName="rag-api", mcp_auth_mode=McpAuthMode.OAUTH)
    client, get_token = _build_server_consent_client(
        pending_consent_store,
        server=server,
        oauth_result=("valid-token", None, None),
    )

    response = client.post("/mcp/consent/server", json={"nonce": "nonce-ready"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "client_branding": None}
    get_token.assert_awaited_once()


def test_approve_server_consent_omits_redirect_for_non_oauth_server(
    pending_consent_store: Mock,
) -> None:
    pending_consent_store.pending["nonce-plain"] = {
        "flow": "server",
        "user_id": USER_ID,
        "client_id": "ext-client",
        "server_path": "/servereverything",
    }
    server = SimpleNamespace(path="/servereverything", serverName="servereverything", mcp_auth_mode=McpAuthMode.NONE)
    client, get_token = _build_server_consent_client(pending_consent_store, server=server)

    response = client.post("/mcp/consent/server", json={"nonce": "nonce-plain"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "client_branding": None}
    get_token.assert_not_awaited()

from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from registry.api.v1.mcp.consent_routes import router
from registry.auth.dependencies import get_current_user
from registry.constants import PENDING_CONSENT_FLOW_FIELD, DownstreamOAuthConstants, PendingConsentFlow
from registry.core.config import settings
from registry.deps import (
    get_a2a_agent_service,
    get_authorization_resolver,
    get_consent_store,
    get_mcp_service,
    get_oauth_state_store,
    get_pending_consent_store,
    get_server_service,
)
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.directory import (
    CurrentAuthorization,
    UserAuthorizationResolver,
)

USER_ID = "507f1f77bcf86cd799439011"
# A real registry_app dashboard session never carries the proxy-ops scopes.
REGISTRY_APP_SESSION_SCOPES = ["servers-read", "user-read"]


def _session_user() -> dict:
    return {
        "user_id": USER_ID,
        "username": "alice",
        "groups": [],
        "scopes": list(REGISTRY_APP_SESSION_SCOPES),
        "auth_method": "traditional",
        "provider": "local",
        "auth_source": "jwt_session_auth",
        "client_id": settings.registry_app_name,
    }


def _resolver_stub(scopes: list[str] | None = None) -> Mock:
    resolver = Mock(spec=UserAuthorizationResolver)
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=Mock(),
            scope_groups=["jarvis-registry-users"],
            scopes=[DownstreamOAuthConstants.PROXY_OPS_SCOPE] if scopes is None else scopes,
        )
    )
    return resolver


def _build_client(
    pending_consent_store: Mock,
    client_metadata: dict | None = None,
    *,
    authorization_resolver: Mock | None = None,
    store_mock: Mock | None = None,
    mcp_service_mock: Mock | None = None,
    server_service_mock: Mock | None = None,
    consent_store_mock: Mock | None = None,
) -> TestClient:
    if store_mock is None:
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
    resolver = authorization_resolver if authorization_resolver is not None else _resolver_stub()
    app.dependency_overrides[get_authorization_resolver] = lambda: resolver
    if mcp_service_mock is not None:
        app.dependency_overrides[get_mcp_service] = lambda: mcp_service_mock
    if server_service_mock is not None:
        app.dependency_overrides[get_server_service] = lambda: server_service_mock
    if consent_store_mock is not None:
        app.dependency_overrides[get_consent_store] = lambda: consent_store_mock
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


_LEGACY_TAGGED_DEVICE_RECORD = {
    # A per-server device consent written by a pre-AS-2090 pod: tagged as a downstream record.
    PENDING_CONSENT_FLOW_FIELD: PendingConsentFlow.DOWNSTREAM.value,
    "flow_type": "device",
    "user_id": USER_ID,
    "client_id": "ext-client",
    "server_path": "github",
    "device_code": "legacy-device-code",
}
_AUTH_SERVER_CLI_DEVICE_RECORD = {
    # auth-server's CLI device consent, untagged and shaped like its own consent page's record.
    "flow_type": "device",
    "user_id": USER_ID,
    "client_id": "jarvis-registry-cli",
    "device_code": "cli-device-code",
    "server_path": "github",
}
_TAGGED_DEVICE_CODE_RECORD = {
    # A device_code alone, without flow_type, is still a device record.
    PENDING_CONSENT_FLOW_FIELD: PendingConsentFlow.SERVER.value,
    "user_id": USER_ID,
    "client_id": "ext-client",
    "server_path": "github",
    "device_code": "dev-code",
}


@pytest.mark.parametrize(
    "record",
    [_LEGACY_TAGGED_DEVICE_RECORD, _AUTH_SERVER_CLI_DEVICE_RECORD, _TAGGED_DEVICE_CODE_RECORD],
    ids=["legacy-tagged-downstream", "auth-server-cli", "device-code-only"],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/mcp/consent/downstream"),
        ("POST", "/mcp/consent/downstream"),
        ("POST", "/mcp/consent/downstream/deny"),
        ("GET", "/mcp/consent/server"),
        ("POST", "/mcp/consent/server"),
        ("POST", "/mcp/consent/server/deny"),
        ("GET", "/mcp/consent/agent"),
        ("POST", "/mcp/consent/agent"),
        ("POST", "/mcp/consent/agent/deny"),
    ],
)
def test_consent_pages_reject_device_records_without_consuming(
    method: str, path: str, record: dict, pending_consent_store: Mock
) -> None:
    pending_consent_store.pending["device-nonce"] = dict(record)
    consent_store = Mock()
    consent_store.grant_client_consent = AsyncMock()
    client = _build_client(
        pending_consent_store,
        consent_store_mock=consent_store,
        mcp_service_mock=Mock(),
        server_service_mock=Mock(),
    )
    client.app.dependency_overrides[get_a2a_agent_service] = lambda: Mock()

    if method == "GET":
        response = client.get(path, params={"nonce": "device-nonce"})
    else:
        response = client.post(path, json={"nonce": "device-nonce"})

    assert response.status_code == 404
    assert pending_consent_store.pending.get("device-nonce") == record
    consent_store.grant_client_consent.assert_not_awaited()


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

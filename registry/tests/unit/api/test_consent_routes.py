from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from registry.api.v1.mcp.consent_routes import router
from registry.auth.dependencies import get_current_user
from registry.constants import DownstreamOAuthConstants
from registry.core.config import settings
from registry.deps import (
    get_authorization_resolver,
    get_consent_store,
    get_mcp_service,
    get_oauth_state_store,
    get_pending_consent_store,
    get_server_service,
)
from registry_pkgs.core.consent_store import ConsentStore
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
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


def _device_approval_fixture(
    pending_consent_store: Mock,
    authorization_resolver: Mock,
) -> tuple[TestClient, dict[str, dict], Mock]:
    device_codes = {
        "dev-code-1": {
            "user_id": USER_ID,
            "server_path": "github",
            "client_id": "ext-client",
            "status": "pending",
        }
    }
    store_mock = Mock(spec=DownstreamOAuthStoreProtocol)
    store_mock.get_device_code = AsyncMock(side_effect=lambda code: device_codes.get(code))

    async def _update_device_code(code: str, data: dict) -> bool:
        if code not in device_codes:
            return False
        device_codes[code] = dict(data)
        return True

    store_mock.update_device_code = AsyncMock(side_effect=_update_device_code)
    mcp_service_mock = Mock()
    mcp_service_mock.oauth_service.initiate_oauth_flow = AsyncMock()
    consent_store_mock = Mock(spec=ConsentStore)
    consent_store_mock.grant_client_consent = AsyncMock()

    pending_consent_store.pending["nonce-device"] = {
        "flow_type": "device",
        "user_id": USER_ID,
        "client_id": "ext-client",
        "server_path": "github",
        "device_code": "dev-code-1",
    }

    client = _build_client(
        pending_consent_store,
        authorization_resolver=authorization_resolver,
        store_mock=store_mock,
        mcp_service_mock=mcp_service_mock,
        server_service_mock=Mock(),
        consent_store_mock=consent_store_mock,
    )
    return client, device_codes, consent_store_mock


MISSING_PROXY_OPS_DETAIL = {"detail": "Your account does not have MCP proxy access (mcp-proxy-ops)."}
IDP_UNAVAILABLE_DETAIL = {"detail": "Identity provider is temporarily unavailable; retry later."}


@pytest.mark.parametrize(
    ("resolver_scopes", "resolver_error", "status_code", "detail", "device_status"),
    [
        pytest.param(["user-read"], None, 403, MISSING_PROXY_OPS_DETAIL, "denied", id="missing-scope"),
        pytest.param(
            None, UserNoLongerAuthorizedError("offboarded"), 403, MISSING_PROXY_OPS_DETAIL, "denied", id="offboarded"
        ),
        pytest.param(
            None, AuthorizationLookupUnavailableError("idp down"), 503, IDP_UNAVAILABLE_DETAIL, "failed", id="idp-down"
        ),
    ],
)
def test_device_consent_approval_rejection_records_device_status(
    pending_consent_store: Mock,
    monkeypatch: pytest.MonkeyPatch,
    resolver_scopes: list[str] | None,
    resolver_error: Exception | None,
    status_code: int,
    detail: dict,
    device_status: str,
) -> None:
    """A 403 marks the device code denied; a 503 (IdP outage) marks it failed, not denied."""
    initiate_device_layer_a = AsyncMock()
    monkeypatch.setattr("registry.api.v1.mcp.consent_routes.initiate_device_layer_a", initiate_device_layer_a)
    resolver = _resolver_stub(scopes=resolver_scopes)
    if resolver_error is not None:
        resolver.resolve.side_effect = resolver_error
    client, device_codes, consent_store_mock = _device_approval_fixture(pending_consent_store, resolver)

    response = client.post("/mcp/consent/downstream", json={"nonce": "nonce-device"})

    assert response.status_code == status_code
    assert response.json() == detail
    assert device_codes["dev-code-1"]["status"] == device_status
    resolver.resolve.assert_awaited_once_with(USER_ID)
    initiate_device_layer_a.assert_not_awaited()
    consent_store_mock.grant_client_consent.assert_not_called()

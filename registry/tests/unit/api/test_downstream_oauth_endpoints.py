"""Unit tests for the Layer B downstream OAuth endpoints (registry-as-AS):
``/downstream/oauth/authorize`` and ``/downstream/oauth/token``.
"""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError

from registry.api.v1.mcp.consent_routes import router as consent_router
from registry.api.v1.mcp.oauth_router import router
from registry.auth.dependencies import get_current_user
from registry.constants import DownstreamOAuthConstants
from registry.core.config import settings
from registry.deps import (
    get_a2a_agent_service,
    get_authorization_resolver,
    get_consent_store,
    get_mcp_service,
    get_oauth_state_store,
    get_pending_consent_store,
    get_redis_client,
    get_server_service,
)
from registry_pkgs.core.consent_store import ConsentStore
from registry_pkgs.core.downstream_oauth import DEVICE_CODE_GRANT_TYPE, downstream_mcp_code_key
from registry_pkgs.core.jwt_tokens import verify_managed_agent_token
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
)

REGISTERED_REDIRECT_URIS = ["http://localhost:33418/cb", "https://app.example.com/cb"]

USER_A = "507f1f77bcf86cd799439011"
USER_B = "507f1f77bcf86cd799439012"
CODE = "upstream-auth-code-xyz"
VERIFIER = "verifier-0123456789-0123456789-0123456789-0123456789"
# A real registry_app dashboard session never carries the proxy-ops scopes: the client's scope
# limit removes them, so proxy access must come from the live authorization resolver.
REGISTRY_APP_SESSION_SCOPES = ["servers-read", "user-read"]
MISSING_PROXY_OPS_DETAIL = {"detail": "Your account does not have MCP proxy access (mcp-proxy-ops)."}
IDP_UNAVAILABLE_DETAIL = {"detail": "Identity provider is temporarily unavailable; retry later."}


def _session_user(user_id: str = USER_A) -> dict:
    return {
        "user_id": user_id,
        "username": "alice",
        "groups": [],
        "scopes": list(REGISTRY_APP_SESSION_SCOPES),
        "auth_method": "traditional",
        "provider": "local",
        "auth_source": "jwt_session_auth",
        "client_id": settings.registry_app_name,
    }


@pytest.fixture
def redis_mock() -> Mock:
    return Mock(spec=Redis, getdel=AsyncMock())


@pytest.fixture
def store_mock() -> Mock:
    store = Mock(spec=DownstreamOAuthStoreProtocol)
    refresh_tokens: dict[str, dict] = {}

    # The direct-connect client registered (via DCR against auth-server) these redirect_uris.
    store.get_client.return_value = {"redirect_uris": list(REGISTERED_REDIRECT_URIS)}
    store.validate_client_credentials.return_value = True
    store.get_refresh_token.return_value = None
    store.rotate_refresh_token.return_value = None
    store.refresh_tokens = refresh_tokens
    return store


@pytest.fixture
def consent_store_mock() -> Mock:
    store = Mock(spec=ConsentStore)
    store.get_client_grant_id.return_value = "1"
    store.grant_client_consent.return_value = "1"
    store.has_server_consent.return_value = True
    store.grant_server_consent.return_value = True
    store.has_agent_consent.return_value = True
    store.grant_agent_consent.return_value = True
    return store


@pytest.fixture
def mcp_service_mock() -> Mock:
    svc = Mock()
    svc.oauth_service.initiate_oauth_flow = AsyncMock(
        return_value=("flow-1", "https://github.com/login/oauth/authorize?x=1", None)
    )
    return svc


@pytest.fixture
def server_service_mock() -> Mock:
    svc = Mock()
    server = Mock()
    server.path = "/github"
    server.serverName = "github"
    svc.get_server_by_path = AsyncMock(return_value=server)
    svc.extract_server_path = AsyncMock(return_value="/github")
    return svc


@pytest.fixture
def a2a_agent_service_mock() -> Mock:
    svc = Mock()
    agent = Mock()
    agent.path = "/research"
    agent.config.title = "Research Agent"
    svc.get_agent_by_path = AsyncMock(return_value=agent)
    return svc


@pytest.fixture
def authorization_resolver_mock() -> Mock:
    resolver = Mock(spec=UserAuthorizationResolver)
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=Mock(),
            scope_groups=["jarvis-registry-users"],
            scopes=[DownstreamOAuthConstants.PROXY_OPS_SCOPE],
        )
    )
    return resolver


@pytest.fixture
def client(
    redis_mock,
    mcp_service_mock,
    server_service_mock,
    a2a_agent_service_mock,
    store_mock,
    consent_store_mock,
    pending_consent_store,
    authorization_resolver_mock,
) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.include_router(consent_router)
    app.dependency_overrides[get_redis_client] = lambda: redis_mock
    app.dependency_overrides[get_mcp_service] = lambda: mcp_service_mock
    app.dependency_overrides[get_server_service] = lambda: server_service_mock
    app.dependency_overrides[get_a2a_agent_service] = lambda: a2a_agent_service_mock
    app.dependency_overrides[get_oauth_state_store] = lambda: store_mock
    app.dependency_overrides[get_consent_store] = lambda: consent_store_mock
    app.dependency_overrides[get_pending_consent_store] = lambda: pending_consent_store
    app.dependency_overrides[get_authorization_resolver] = lambda: authorization_resolver_mock
    # By default the authorize endpoint sees a session for USER_A (matches the URL user_id).
    app.dependency_overrides[get_current_user] = lambda: _session_user(USER_A)
    return TestClient(app)


def _stored_entry(
    user_id: str = USER_A,
    server_path: str = "github",
    client_id: str = "claude",
    redirect_uri: str = "http://localhost:33418/cb",
) -> str:
    return json.dumps(
        {
            "code_challenge": create_s256_code_challenge(VERIFIER),
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "user_id": user_id,
            "server_path": server_path,
        }
    )


def _downstream_consent(user_id: str = USER_A) -> dict[str, str]:
    return {
        "user_id": user_id,
        "server_path": "github",
        "client_id": "claude",
        "response_type": "code",
        "redirect_uri": REGISTERED_REDIRECT_URIS[0],
        "code_challenge": "abc",
        "code_challenge_method": "S256",
        "state": "state-1",
    }


def test_authorize_redirects_to_provider(client, redis_mock):
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == "https://github.com/login/oauth/authorize?x=1"


def test_authorize_without_client_consent_redirects_to_frontend(
    client,
    consent_store_mock,
    pending_consent_store,
    mcp_service_mock,
):
    consent_store_mock.get_client_grant_id.return_value = None

    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )

    assert resp.status_code == 307
    assert resp.headers["location"].startswith(f"{settings.registry_client_url}/consent/downstream?nonce=")
    assert len(pending_consent_store.pending) == 1
    pending = next(iter(pending_consent_store.pending.values()))
    assert pending["consent_flow"] == "downstream"
    assert pending["user_id"] == USER_A
    assert pending["client_id"] == "claude"
    assert pending["server_path"] == "github"
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_registry_client_skips_consent_gate(
    client,
    consent_store_mock,
    pending_consent_store,
    mcp_service_mock,
):
    consent_store_mock.get_client_grant_id.return_value = None
    mcp_service_mock.oauth_service.initiate_oauth_flow.reset_mock()

    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={
            "client_id": settings.jwt_token_config.registry_client_id,
            "redirect_uri": "http://localhost:33418/cb",
            "code_challenge": "abc",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 307
    assert resp.headers["location"] == "https://github.com/login/oauth/authorize?x=1"
    assert pending_consent_store.pending == {}
    consent_store_mock.get_client_grant_id.assert_not_called()
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_called_once()
    ctx = mcp_service_mock.oauth_service.initiate_oauth_flow.await_args.kwargs["mcp_client_context"]
    assert "consent_grant_id" not in ctx


def test_authorize_preserves_current_consent_grant_in_context(
    client: TestClient, consent_store_mock: Mock, mcp_service_mock: Mock
) -> None:
    consent_store_mock.get_client_grant_id.return_value = "grant-1"

    response = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )

    assert response.status_code == 307
    ctx = mcp_service_mock.oauth_service.initiate_oauth_flow.await_args.kwargs["mcp_client_context"]
    assert ctx["consent_grant_id"] == "grant-1"
    consent_store_mock.get_client_grant_id.assert_awaited_once_with(USER_A, "claude")


def test_authorize_invalid_user_id_returns_400(client):
    resp = client.get(
        "/mcp/downstream/oauth/authorize/mcpgw/github",
        params={"client_id": "claude", "redirect_uri": "http://x/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_authorize_unknown_server_returns_404(client, server_service_mock):
    server_service_mock.extract_server_path = AsyncMock(return_value=None)
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/ghost",
        params={"client_id": "claude", "redirect_uri": "https://x/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 404


def test_authorize_rejects_unsupported_response_type(client, mcp_service_mock):
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={
            "client_id": "claude",
            "redirect_uri": "https://app.example.com/cb",
            "code_challenge": "abc",
            "response_type": "token",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_rejects_non_s256_challenge_method(client, mcp_service_mock):
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={
            "client_id": "claude",
            "redirect_uri": "https://app.example.com/cb",
            "code_challenge": "abc",
            "code_challenge_method": "plain",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_rejects_dangerous_redirect_scheme(client, mcp_service_mock):
    # Dangerous browser-executing schemes (javascript:, data:, …) must be blocked before
    # they reach the 302 redirect sink.  Native private-use schemes (vscode://, …) are allowed.
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={
            "client_id": "claude",
            "redirect_uri": "javascript:alert(1)",
            "code_challenge": "abc",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_accepts_native_scheme_redirect_uri(client, store_mock, mcp_service_mock):
    # RFC 8252 §7.1 private-use schemes (e.g. vscode://) must be accepted structurally and
    # proceed to the provider when the URI is registered for the client.
    native_uri = "vscode://saoudrizwan.claude-dev/oauth"
    store_mock.get_client.return_value = {"redirect_uris": [native_uri]}
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": native_uri, "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_called_once()


def test_authorize_rejects_unregistered_redirect_uri(
    client,
    store_mock,
    pending_consent_store,
    mcp_service_mock,
):
    store_mock.get_client.return_value = {"redirect_uris": ["https://other.example.com/cb"]}
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "https://app.example.com/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert resp.json() == {"detail": "redirect_uri is not registered for this client"}
    assert pending_consent_store.pending == {}
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_rejects_unknown_client(client, store_mock, mcp_service_mock):
    store_mock.get_client.return_value = None
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "ghost", "redirect_uri": "https://app.example.com/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


@pytest.mark.parametrize(
    ("client_metadata", "redirect_uri", "expected_error"),
    [
        (None, "http://127.0.0.1:45678/callback", "invalid_client"),
        (None, "http://localhost:45678/callback", "invalid_client"),
        (None, "https://vscode.dev/redirect", "invalid_client"),
        ({"redirect_uris": ["https://other.example.com/cb"]}, "http://localhost:45678/callback", "invalid_request"),
    ],
)
def test_authorize_gates_safe_unverified_redirect_errors_through_consent(
    client,
    store_mock,
    pending_consent_store,
    mcp_service_mock,
    client_metadata,
    redirect_uri,
    expected_error,
):
    store_mock.get_client.return_value = client_metadata

    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={
            "client_id": "ghost",
            "redirect_uri": redirect_uri,
            "code_challenge": "abc",
            "state": "client-state",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert resp.headers["location"].startswith(f"{settings.registry_client_url}/consent/downstream-error?nonce=")
    pending = next(iter(pending_consent_store.pending.values()))
    assert pending == {
        "flow_type": "downstream_error",
        "user_id": USER_A,
        "server_path": "github",
        "redirect_uri": redirect_uri,
        "error": expected_error,
        "error_description": (
            "unknown client_id"
            if expected_error == "invalid_client"
            else "redirect_uri is not registered for this client"
        ),
        "client_state": "client-state",
    }
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://vscode.dev/redirect/extra",
        "https://app.example.com/cb",
    ],
)
def test_authorize_unknown_client_keeps_plain_json_for_unsafe_redirect(
    client,
    store_mock,
    pending_consent_store,
    redirect_uri,
):
    store_mock.get_client.return_value = None

    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "ghost", "redirect_uri": redirect_uri, "code_challenge": "abc"},
        follow_redirects=False,
    )

    assert resp.status_code == 400
    assert resp.json() == {"detail": "unknown client_id"}
    assert pending_consent_store.pending == {}


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "http://evil.example\\@localhost/callback",
        "http://user@localhost/callback",
        "http://localhost:0/callback",
    ],
)
def test_authorize_rejects_ambiguous_loopback_without_creating_consent(
    client,
    store_mock,
    pending_consent_store,
    redirect_uri,
):
    store_mock.get_client.return_value = None

    response = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "ghost", "redirect_uri": redirect_uri, "code_challenge": "abc"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert pending_consent_store.pending == {}


def test_regular_downstream_approval_rejects_error_payload_without_consuming(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["error-nonce"] = {
        "flow_type": "downstream_error",
        "user_id": USER_A,
        "server_path": "github",
        "redirect_uri": "http://localhost:33418/callback",
        "error": "invalid_client",
        "error_description": "unknown client_id",
        "client_state": "state-1",
    }

    response = client.post("/mcp/consent/downstream", json={"nonce": "error-nonce"})

    assert response.status_code == 404
    assert pending_consent_store.pending.get("error-nonce") is not None
    consent_store_mock.grant_client_consent.assert_not_called()


@pytest.mark.parametrize(
    ("owner", "record"),
    [
        pytest.param(
            "downstream", {"consent_flow": "downstream", **_downstream_consent()}, id="tagged-authorization-code"
        ),
        pytest.param(
            None,
            {"consent_flow": "downstream", "flow_type": "device", "server_path": "github", "device_code": "device-1"},
            id="tagged-device",
        ),
        # The tag wins over a record shape that the untagged fallback would reject.
        pytest.param("server", {"consent_flow": "server", "server_path": "/github", "state": "s"}, id="tagged-server"),
        pytest.param("agent", {"consent_flow": "agent", "agent_path": "/research", "state": "s"}, id="tagged-agent"),
        pytest.param(None, {"consent_flow": "unknown", "server_path": "/github"}, id="unknown-tag"),
        pytest.param(None, {"consent_flow": None, "server_path": "/github"}, id="null-tag"),
        pytest.param("downstream", _downstream_consent(), id="untagged-authorization-code"),
        pytest.param(
            None,
            {"flow_type": "device", "server_path": "github", "device_code": "device-1"},
            id="untagged-device",
        ),
        pytest.param("server", {"server_path": "/github"}, id="untagged-server"),
        pytest.param("agent", {"agent_path": "/research"}, id="untagged-agent"),
        pytest.param(None, {"flow_type": "unknown", "server_path": "/github"}, id="untagged-unknown-flow-type"),
        pytest.param(None, {"response_type": "code", "server_path": "github"}, id="untagged-incomplete-code"),
        pytest.param(
            None,
            {"flow_type": "device", "device_code": "device-1", "session_data": {"client_id": "claude"}},
            id="auth-server-device",
        ),
    ],
)
def test_pending_consent_is_visible_only_to_its_own_flow(
    client: TestClient,
    pending_consent_store: Mock,
    consent_store_mock: Mock,
    owner: str | None,
    record: dict[str, str],
) -> None:
    record = {"user_id": USER_A, "client_id": "claude", **record}
    pending_consent_store.pending["test-link"] = record
    nonce = {"nonce": "test-link"}
    for flow in ("downstream", "server", "agent"):
        if flow == owner:
            continue
        url = f"/mcp/consent/{flow}"
        context = client.get(url, params=nonce)
        assert context.status_code == 404
        for action in (url, f"{url}/deny"):
            decision = client.post(action, json=nonce)
            assert decision.status_code == 404
            assert decision.json() == {"detail": "This consent link has expired."}
    consent_store_mock.grant_client_consent.assert_not_called()
    consent_store_mock.grant_server_consent.assert_not_called()
    consent_store_mock.grant_agent_consent.assert_not_called()
    assert pending_consent_store.pending.get("test-link") == record
    if owner is not None:
        context = client.get(f"/mcp/consent/{owner}", params=nonce)
        assert context.status_code == 200
        denied = client.post(f"/mcp/consent/{owner}/deny", json=nonce)
        assert denied.status_code == 200
        assert pending_consent_store.pending.get("test-link") is None


def test_authorize_session_user_mismatch_returns_403(client, mcp_service_mock):
    # AS-1545 review #3: a logged-in user (USER_B) cannot initiate a downstream flow for another
    # user's account (USER_A in the URL) — that would inject a token into the victim's account.
    client.app.dependency_overrides[get_current_user] = lambda: _session_user(USER_B)
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    # The Layer A flow must never be initiated for a mismatched session.
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_unauthenticated_is_not_public(client, mcp_service_mock):
    # AS-1545 review #3: with no session, the real get_current_user dependency rejects the request
    # (401). In production the UnifiedAuthMiddleware 401s first; either way authorize is not public
    # and the downstream flow is never initiated.
    client.app.dependency_overrides.pop(get_current_user)
    resp = client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 401
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_get_downstream_consent_context_returns_client_metadata(
    client,
    pending_consent_store,
    store_mock,
):
    pending_consent_store.pending["nonce-1"] = _downstream_consent()
    store_mock.get_client.return_value = {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
        "redirect_uris": list(REGISTERED_REDIRECT_URIS),
    }

    resp = client.get("/mcp/consent/downstream", params={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "redirect_uri": "http://localhost:33418/cb",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
        "server_path": "github",
        "scopes": [
            {
                "name": "mcp-proxy-ops",
                "description": "Act on your behalf to connect to and call tools on your registered MCP servers.",
            }
        ],
    }


def test_get_downstream_consent_context_rejects_other_user(client, pending_consent_store):
    pending_consent_store.pending["nonce-1"] = _downstream_consent(USER_B)

    resp = client.get("/mcp/consent/downstream", params={"nonce": "nonce-1"})

    assert resp.status_code == 404


def test_approve_downstream_consent_grants_and_returns_redirect(
    client,
    pending_consent_store,
    consent_store_mock,
    mcp_service_mock,
):
    pending_consent_store.pending["nonce-1"] = _downstream_consent()

    resp = client.post("/mcp/consent/downstream", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"redirect_url": "https://github.com/login/oauth/authorize?x=1"}
    consent_store_mock.grant_client_consent.assert_awaited_once_with(USER_A, "claude")
    assert pending_consent_store.pending.get("nonce-1") is None
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_called_once()


def test_approve_downstream_consent_rejects_reused_nonce(client):
    resp = client.post("/mcp/consent/downstream", json={"nonce": "missing"})

    assert resp.status_code == 404


def test_approve_downstream_consent_rejects_other_user_without_consuming_nonce(
    client,
    pending_consent_store,
    consent_store_mock,
):
    """A wrong-user approval attempt must not destroy the nonce for its rightful owner."""
    pending_consent_store.pending["nonce-1"] = _downstream_consent()
    client.app.dependency_overrides[get_current_user] = lambda: _session_user(USER_B)

    resp = client.post("/mcp/consent/downstream", json={"nonce": "nonce-1"})

    assert resp.status_code == 404
    assert pending_consent_store.pending.get("nonce-1") is not None
    consent_store_mock.grant_client_consent.assert_not_called()


def test_deny_downstream_consent_removes_pending_without_granting(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = _downstream_consent()

    resp = client.post("/mcp/consent/downstream/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "denied", "client_branding": None}
    consent_store_mock.grant_client_consent.assert_not_called()
    assert pending_consent_store.pending.get("nonce-1") is None


def test_deny_downstream_consent_rejects_other_user(client, pending_consent_store):
    pending_consent_store.pending["nonce-1"] = _downstream_consent(USER_B)

    resp = client.post("/mcp/consent/downstream/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 404
    assert pending_consent_store.pending.get("nonce-1") is not None


def test_deny_downstream_consent_rejects_reused_nonce(client):
    resp = client.post("/mcp/consent/downstream/deny", json={"nonce": "missing"})

    assert resp.status_code == 404


def test_get_server_consent_context_returns_client_and_server_metadata(
    client,
    pending_consent_store,
    store_mock,
):
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "server_path": "/github",
        "client_id": "claude",
    }
    store_mock.get_client.return_value = {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
    }

    resp = client.get("/mcp/consent/server", params={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
        "server_path": "/github",
        "server_name": "github",
    }


def test_get_server_consent_context_rejects_other_user(client, pending_consent_store):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_B, "server_path": "/github", "client_id": "claude"}

    resp = client.get("/mcp/consent/server", params={"nonce": "nonce-1"})

    assert resp.status_code == 404


def test_approve_server_consent_grants_and_consumes_nonce(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "server_path": "/github",
        "client_id": "claude",
    }

    resp = client.post("/mcp/consent/server", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "client_branding": None}
    consent_store_mock.grant_server_consent.assert_awaited_once_with(
        USER_A, "claude", "/github", require_app_consent=True
    )
    assert pending_consent_store.pending.get("nonce-1") is None


@pytest.mark.parametrize("resource", ["server", "agent"])
@pytest.mark.parametrize("client_id", ["mcp-client-revoked", "user-generated"])
async def test_resource_approval_after_app_revocation(
    client: TestClient, pending_consent_store: Mock, resource: str, client_id: str
) -> None:
    store = ConsentStore(FakeAsyncRedis(decode_responses=True), "test")
    client.app.dependency_overrides[get_consent_store] = lambda: store
    await store.grant_client_consent(USER_A, client_id)
    pending_consent_store.pending["old"] = {"user_id": USER_A, "client_id": client_id, f"{resource}_path": "/search"}
    await store.delete_clients(USER_A, [client_id])
    async with AsyncClient(transport=ASGITransport(app=client.app), base_url="http://testserver") as http:
        response = await http.post(f"/mcp/consent/{resource}", json={"nonce": "old"})
        repeated = await http.post(f"/mcp/consent/{resource}", json={"nonce": "old"})

    has_approval = store.has_server_consent if resource == "server" else store.has_agent_consent
    if client_id == "user-generated":
        assert response.status_code == 200
        assert await has_approval(USER_A, client_id, "/search")
    else:
        assert response.status_code == 409
        assert response.json() == {
            "detail": "This app's access was revoked. Reconnect it from your AI app, then try again."
        }
        assert not await has_approval(USER_A, client_id, "/search")
    assert repeated.status_code == 404


def test_approve_server_consent_rejects_lost_consume_race(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "server_path": "/github", "client_id": "claude"}
    pending_consent_store.consume.side_effect = None
    pending_consent_store.consume.return_value = None

    response = client.post("/mcp/consent/server", json={"nonce": "nonce-1"})

    assert response.status_code == 404
    consent_store_mock.grant_server_consent.assert_not_called()


def test_approve_server_consent_returns_mode1_branding(
    client,
    pending_consent_store,
    consent_store_mock,
):
    """Mode 1 (mcpgw) pending records carry elicitation_id/client_branding; approval echoes the
    branding back so the frontend can deep-link the user back to their AI app. The stateless gateway
    holds no live session, so no elicitation/complete notification is sent."""
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "server_path": "/github",
        "client_id": "claude",
        "elicitation_id": "elicit-1",
        "client_branding": "vscode",
    }

    resp = client.post("/mcp/consent/server", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "client_branding": "vscode"}


def test_approve_server_consent_rejects_reused_nonce(client):
    resp = client.post("/mcp/consent/server", json={"nonce": "missing"})

    assert resp.status_code == 404


def test_approve_server_consent_rejects_other_user_without_consuming_nonce(
    client,
    pending_consent_store,
    consent_store_mock,
):
    """A wrong-user approval attempt must not destroy the nonce for its rightful owner."""
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "server_path": "/github", "client_id": "claude"}
    client.app.dependency_overrides[get_current_user] = lambda: _session_user(USER_B)

    resp = client.post("/mcp/consent/server", json={"nonce": "nonce-1"})

    assert resp.status_code == 404
    assert pending_consent_store.pending.get("nonce-1") is not None
    consent_store_mock.grant_server_consent.assert_not_called()


def test_deny_server_consent_removes_pending_without_granting(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "server_path": "/github", "client_id": "claude"}

    resp = client.post("/mcp/consent/server/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "denied", "client_branding": None}
    consent_store_mock.grant_server_consent.assert_not_called()
    assert pending_consent_store.pending.get("nonce-1") is None


def test_deny_server_consent_returns_mode1_branding_without_granting(
    client,
    pending_consent_store,
    consent_store_mock,
):
    """Denying a Mode 1 (mcpgw) elicitation echoes the branding for the deep-link back but grants
    nothing; no elicitation/complete notification is sent in stateless mode."""
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "server_path": "/github",
        "client_id": "claude",
        "elicitation_id": "elicit-1",
        "client_branding": "claude",
    }

    resp = client.post("/mcp/consent/server/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "denied", "client_branding": "claude"}
    consent_store_mock.grant_server_consent.assert_not_called()


def test_deny_server_consent_rejects_other_user(client, pending_consent_store):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_B, "server_path": "/github", "client_id": "claude"}

    resp = client.post("/mcp/consent/server/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 404
    assert pending_consent_store.pending.get("nonce-1") is not None


def test_deny_server_consent_rejects_reused_nonce(client):
    resp = client.post("/mcp/consent/server/deny", json={"nonce": "missing"})

    assert resp.status_code == 404


def test_get_agent_consent_context_returns_client_and_agent_metadata(
    client,
    pending_consent_store,
    store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "agent_path": "/research", "client_id": "claude"}
    store_mock.get_client.return_value = {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
    }

    resp = client.get("/mcp/consent/agent", params={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {
        "client_name": "Claude",
        "client_uri": "https://claude.ai",
        "ip_address": "203.0.113.7",
        "registered_at": 1_700_000_000,
        "agent_path": "/research",
        "agent_name": "Research Agent",
    }


def test_get_agent_consent_context_falls_back_to_path_when_agent_is_missing(
    client,
    pending_consent_store,
    a2a_agent_service_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "agent_path": "/missing", "client_id": "claude"}
    a2a_agent_service_mock.get_agent_by_path.return_value = None

    resp = client.get("/mcp/consent/agent", params={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json()["agent_name"] == "/missing"


def test_get_agent_consent_context_rejects_other_user(client, pending_consent_store):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_B, "agent_path": "/research", "client_id": "claude"}

    resp = client.get("/mcp/consent/agent", params={"nonce": "nonce-1"})

    assert resp.status_code == 404


def test_approve_agent_consent_grants_and_consumes_nonce(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "agent_path": "/research", "client_id": "claude"}

    resp = client.post("/mcp/consent/agent", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "client_branding": None}
    consent_store_mock.grant_agent_consent.assert_awaited_once_with(
        USER_A, "claude", "/research", require_app_consent=True
    )
    assert pending_consent_store.pending.get("nonce-1") is None


def test_approve_agent_consent_returns_mode1_branding(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "agent_path": "/research",
        "client_id": "claude",
        "elicitation_id": "elicit-1",
        "client_branding": "cursor",
    }

    resp = client.post("/mcp/consent/agent", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "client_branding": "cursor"}
    consent_store_mock.grant_agent_consent.assert_awaited_once_with(
        USER_A, "claude", "/research", require_app_consent=True
    )


def test_approve_agent_consent_rejects_other_user_without_consuming_nonce(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "agent_path": "/research", "client_id": "claude"}
    client.app.dependency_overrides[get_current_user] = lambda: _session_user(USER_B)

    resp = client.post("/mcp/consent/agent", json={"nonce": "nonce-1"})

    assert resp.status_code == 404
    assert pending_consent_store.pending.get("nonce-1") is not None
    consent_store_mock.grant_agent_consent.assert_not_called()


def test_deny_agent_consent_removes_pending_without_granting(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {"user_id": USER_A, "agent_path": "/research", "client_id": "claude"}

    resp = client.post("/mcp/consent/agent/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "denied", "client_branding": None}
    consent_store_mock.grant_agent_consent.assert_not_called()
    assert pending_consent_store.pending.get("nonce-1") is None


def test_deny_agent_consent_returns_branding_without_granting(
    client,
    pending_consent_store,
    consent_store_mock,
):
    pending_consent_store.pending["nonce-1"] = {
        "user_id": USER_A,
        "agent_path": "/research",
        "client_id": "claude",
        "elicitation_id": "elicit-1",
        "client_branding": "vscode",
    }

    resp = client.post("/mcp/consent/agent/deny", json={"nonce": "nonce-1"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "denied", "client_branding": "vscode"}
    consent_store_mock.grant_agent_consent.assert_not_called()


def _post_token(
    client,
    *,
    user_id=USER_A,
    server_path="github",
    code=CODE,
    client_id="claude",
    verifier=VERIFIER,
    redirect_uri="http://localhost:33418/cb",
):
    return client.post(
        f"/mcp/downstream/oauth/token/{user_id}/{server_path}",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
    )


def test_token_happy_path_returns_access_and_refresh_token(client, redis_mock, store_mock):
    redis_mock.getdel.return_value = _stored_entry()
    resp = _post_token(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["scope"] == "mcp-proxy-ops"
    claims = verify_managed_agent_token(settings.jwt_token_config, body["access_token"])
    assert claims["user_id"] == USER_A
    assert claims["server_path"] == "github"
    # One-time use: the code is atomically fetched-and-deleted in a single GETDEL call.
    redis_mock.getdel.assert_awaited_once_with(downstream_mcp_code_key(CODE))
    # The issued refresh token is persisted bound to (user_id, server_path).
    store_mock.save_refresh_token.assert_awaited_once()
    saved = store_mock.save_refresh_token.await_args.args[1]
    assert saved["user_id"] == USER_A
    assert saved["server_path"] == "github"
    assert saved["client_id"] == "claude"


def _assert_token_error(resp, error: str, description: str, status_code: int = 400) -> None:
    assert resp.status_code == status_code
    body = resp.json()
    assert body["error"] == error
    assert body["error_description"] == description
    assert "detail" not in body


def test_token_unknown_code_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = None
    resp = _post_token(client)
    _assert_token_error(resp, "invalid_grant", "invalid or expired code")
    redis_mock.getdel.assert_awaited_once_with(downstream_mcp_code_key(CODE))


def test_token_corrupt_entry_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = "not-json"
    resp = _post_token(client)
    _assert_token_error(resp, "invalid_grant", "invalid or expired code")


def test_token_pkce_mismatch_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = _stored_entry()
    resp = _post_token(client, verifier="wrong-verifier")
    _assert_token_error(resp, "invalid_grant", "PKCE verification failed")


def test_token_client_id_mismatch_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = _stored_entry(client_id="claude")
    resp = _post_token(client, client_id="someone-else")
    _assert_token_error(resp, "invalid_client", "client_id mismatch")


def test_token_redirect_uri_mismatch_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = _stored_entry(redirect_uri="http://localhost:33418/cb")
    resp = _post_token(client, redirect_uri="http://evil.localhost/cb")
    _assert_token_error(resp, "invalid_grant", "redirect_uri mismatch")


def test_token_rejects_cross_user_binding(client, redis_mock):
    # Code minted for USER_A, redeemed under USER_B's token endpoint URL → rejected.
    redis_mock.getdel.return_value = _stored_entry(user_id=USER_A)
    resp = _post_token(client, user_id=USER_B)
    _assert_token_error(resp, "invalid_grant", "code does not match this endpoint")


def test_token_rejects_cross_server_binding(client, redis_mock):
    redis_mock.getdel.return_value = _stored_entry(server_path="github")
    resp = _post_token(client, server_path="slack")
    _assert_token_error(resp, "invalid_grant", "code does not match this endpoint")


def test_token_unsupported_grant_type_returns_400(client, redis_mock):
    redis_mock.getdel.return_value = _stored_entry()
    resp = client.post(
        f"/mcp/downstream/oauth/token/{USER_A}/github",
        data={
            "grant_type": "client_credentials",
            "code": CODE,
            "client_id": "claude",
            "code_verifier": VERIFIER,
            "redirect_uri": "http://localhost:33418/cb",
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "unsupported_grant_type"


# ---- refresh_token grant ----


def _refresh_data(user_id=USER_A, server_path="github", client_id="claude"):
    return {
        "client_id": client_id,
        "user_id": user_id,
        "server_path": server_path,
        "scope": "mcp-proxy-ops",
    }


def _post_refresh(client, *, user_id=USER_A, server_path="github", client_id="claude", refresh_token="rt-old"):
    return client.post(
        f"/mcp/downstream/oauth/token/{user_id}/{server_path}",
        data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token},
    )


def test_refresh_happy_path_rotates_token(client, store_mock):
    store_mock.get_refresh_token.return_value = _refresh_data()
    store_mock.rotate_refresh_token.return_value = _refresh_data()
    resp = _post_refresh(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["scope"] == "mcp-proxy-ops"
    claims = verify_managed_agent_token(settings.jwt_token_config, body["access_token"])
    assert claims["user_id"] == USER_A
    assert claims["server_path"] == "github"
    store_mock.rotate_refresh_token.assert_awaited_once()


def test_refresh_missing_token_returns_400(client, store_mock):
    resp = client.post(
        f"/mcp/downstream/oauth/token/{USER_A}/github",
        data={"grant_type": "refresh_token", "client_id": "claude"},
    )
    _assert_token_error(resp, "invalid_request", "refresh_token is required")


def test_refresh_unknown_token_returns_400(client, store_mock):
    store_mock.get_refresh_token.return_value = None
    _assert_token_error(_post_refresh(client), "invalid_grant", "invalid or expired refresh_token")


def test_refresh_client_id_mismatch_returns_400(client, store_mock):
    store_mock.get_refresh_token.return_value = _refresh_data(client_id="claude")
    _assert_token_error(_post_refresh(client, client_id="someone-else"), "invalid_client", "client_id mismatch")


def test_refresh_rejects_cross_user_binding(client, store_mock):
    store_mock.get_refresh_token.return_value = _refresh_data(user_id=USER_A)
    _assert_token_error(
        _post_refresh(client, user_id=USER_B), "invalid_grant", "refresh_token does not match this endpoint"
    )


def test_refresh_rejects_cross_server_binding(client, store_mock):
    store_mock.get_refresh_token.return_value = _refresh_data(server_path="github")
    _assert_token_error(
        _post_refresh(client, server_path="slack"), "invalid_grant", "refresh_token does not match this endpoint"
    )


def test_refresh_replayed_token_returns_400(client, store_mock):
    # Token passes the read checks but loses the atomic rotation race → rejected.
    store_mock.get_refresh_token.return_value = _refresh_data()
    store_mock.rotate_refresh_token.return_value = None
    resp = _post_refresh(client)
    assert resp.status_code == 400
    # RFC 6749 §5.2: token errors carry a machine-readable `error` code, not `{"detail": ...}`.
    assert resp.json()["error"] == "invalid_grant"


def test_token_errors_use_oauth_error_shape(client, store_mock):
    store_mock.get_refresh_token.return_value = None
    body = _post_refresh(client).json()
    assert body["error"] == "invalid_grant"
    assert "error_description" in body
    assert "detail" not in body


# ---- client_secret validation (M4) ----


def test_token_invalid_client_secret_returns_invalid_client(client, redis_mock, store_mock):
    store_mock.validate_client_credentials.return_value = False
    redis_mock.getdel.return_value = _stored_entry()
    _assert_token_error(_post_token(client), "invalid_client", "invalid client credentials")
    # The code must NOT be consumed when client auth fails.
    redis_mock.getdel.assert_not_called()


def test_refresh_invalid_client_secret_returns_invalid_client(client, store_mock):
    store_mock.validate_client_credentials.return_value = False
    store_mock.get_refresh_token.return_value = _refresh_data()
    _assert_token_error(_post_refresh(client), "invalid_client", "invalid client credentials")
    # Client credentials are checked only after the grant itself is confirmed valid.
    store_mock.get_refresh_token.assert_awaited_once()


def test_refresh_unknown_client_and_token_returns_invalid_grant(client, store_mock):
    # invalid_grant takes precedence over invalid_client (mirrors root-AS ordering in
    # auth-server/routes/oauth_flow.py) so a client can retry /authorize with the same client_id.
    store_mock.validate_client_credentials.return_value = False
    store_mock.get_refresh_token.return_value = None
    _assert_token_error(_post_refresh(client), "invalid_grant", "invalid or expired refresh_token")
    store_mock.validate_client_credentials.assert_not_called()


def test_token_rejects_device_code_grant_as_unsupported(client: TestClient) -> None:
    response = client.post(
        f"/mcp/downstream/oauth/token/{USER_A}/github",
        data={
            "grant_type": DEVICE_CODE_GRANT_TYPE,
            "client_id": "claude",
            "device_code": "device-1",
        },
    )
    _assert_token_error(response, "unsupported_grant_type", f"grant_type '{DEVICE_CODE_GRANT_TYPE}' is not supported")


def test_removed_downstream_device_routes_return_404_when_authenticated(client: TestClient) -> None:
    assert client.post(f"/mcp/downstream/oauth/device/{USER_A}/github", data={"client_id": "claude"}).status_code == 404
    assert client.get("/mcp/consent/device/resolve", params={"user_code": "ABCD-EFGH"}).status_code == 404


def _exchange_consent_grant(
    client: TestClient,
    redis_mock: Mock,
    store_mock: Mock,
    *,
    grant_type: str,
    presented: str | None,
    client_id: str = "claude",
) -> Response:
    if grant_type == "authorization_code":
        payload = json.loads(_stored_entry(client_id=client_id))
    else:
        payload = _refresh_data(client_id=client_id)
    if presented is not None:
        payload["consent_grant_id"] = presented

    if grant_type == "authorization_code":
        redis_mock.getdel.return_value = json.dumps(payload)
        return _post_token(client, client_id=client_id)
    store_mock.get_refresh_token.return_value = payload
    store_mock.rotate_refresh_token.return_value = payload
    return _post_refresh(client, client_id=client_id)


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    ("stored", "presented", "expected_status"),
    [
        pytest.param("1", None, 200, id="legacy"),
        pytest.param("grant-1", "grant-1", 200, id="matching"),
        pytest.param(None, "grant-1", 400, id="revoked"),
        pytest.param("grant-2", "grant-1", 400, id="regranted"),
        pytest.param("grant-2", None, 400, id="legacy-after-regrant"),
    ],
)
def test_token_grants_require_matching_consent(
    client: TestClient,
    redis_mock: Mock,
    store_mock: Mock,
    consent_store_mock: Mock,
    grant_type: str,
    stored: str | None,
    presented: str | None,
    expected_status: int,
) -> None:
    consent_store_mock.get_client_grant_id.return_value = stored

    response = _exchange_consent_grant(client, redis_mock, store_mock, grant_type=grant_type, presented=presented)

    assert response.status_code == expected_status
    consent_store_mock.get_client_grant_id.assert_awaited_once_with(USER_A, "claude")
    if expected_status == 400:
        _assert_token_error(response, "invalid_grant", "User consent is required. Restart the authorization flow.")
        store_mock.save_refresh_token.assert_not_called()
        store_mock.rotate_refresh_token.assert_not_called()
        return

    if grant_type == "authorization_code":
        saved = store_mock.save_refresh_token.await_args.args[1]
    else:
        saved = store_mock.rotate_refresh_token.await_args.kwargs["new_data"]
    assert saved["consent_grant_id"] == stored
    claims = verify_managed_agent_token(settings.jwt_token_config, response.json()["access_token"])
    assert "consent_grant_id" not in claims


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_registry_client_token_grants_skip_consent(
    client: TestClient, redis_mock: Mock, store_mock: Mock, consent_store_mock: Mock, grant_type: str
) -> None:
    consent_store_mock.get_client_grant_id.side_effect = AssertionError("Registry app must not read consent")

    response = _exchange_consent_grant(
        client,
        redis_mock,
        store_mock,
        grant_type=grant_type,
        presented=None,
        client_id=settings.jwt_token_config.registry_client_id,
    )

    assert response.status_code == 200
    consent_store_mock.get_client_grant_id.assert_not_called()
    if grant_type == "authorization_code":
        saved = store_mock.save_refresh_token.await_args.args[1]
    else:
        saved = store_mock.rotate_refresh_token.await_args.kwargs["new_data"]
    assert "consent_grant_id" not in saved


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_token_consent_lookup_failure_returns_server_error(
    client: TestClient, redis_mock: Mock, store_mock: Mock, consent_store_mock: Mock, grant_type: str
) -> None:
    consent_store_mock.get_client_grant_id.side_effect = RedisError("unavailable")

    response = _exchange_consent_grant(client, redis_mock, store_mock, grant_type=grant_type, presented="grant-1")

    _assert_token_error(response, "server_error", "internal server error", status_code=500)
    store_mock.save_refresh_token.assert_not_called()
    store_mock.rotate_refresh_token.assert_not_called()


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_token_grants_reject_when_user_lacks_proxy_ops_scope(
    client: TestClient,
    redis_mock: Mock,
    store_mock: Mock,
    authorization_resolver_mock: Mock,
    grant_type: str,
) -> None:
    authorization_resolver_mock.resolve.return_value = CurrentAuthorization(
        user=Mock(),
        scope_groups=["jarvis-registry-read-only"],
        scopes=["user-read"],
    )

    response = _exchange_consent_grant(client, redis_mock, store_mock, grant_type=grant_type, presented="1")

    _assert_token_error(
        response,
        "invalid_grant",
        "No MCP proxy permission is currently assigned to this account. Please sign in again.",
    )
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    store_mock.save_refresh_token.assert_not_called()
    store_mock.rotate_refresh_token.assert_not_called()


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_token_grants_reject_when_user_no_longer_authorized(
    client: TestClient,
    redis_mock: Mock,
    store_mock: Mock,
    authorization_resolver_mock: Mock,
    grant_type: str,
) -> None:
    authorization_resolver_mock.resolve.side_effect = UserNoLongerAuthorizedError("deleted")

    response = _exchange_consent_grant(client, redis_mock, store_mock, grant_type=grant_type, presented="1")

    _assert_token_error(
        response,
        "invalid_grant",
        "No MCP proxy permission is currently assigned to this account. Please sign in again.",
    )
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    store_mock.save_refresh_token.assert_not_called()
    store_mock.rotate_refresh_token.assert_not_called()


def test_authorization_code_grant_returns_503_when_lookup_unavailable(
    client: TestClient,
    redis_mock: Mock,
    store_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    authorization_resolver_mock.resolve.side_effect = AuthorizationLookupUnavailableError("idp down")

    response = _exchange_consent_grant(client, redis_mock, store_mock, grant_type="authorization_code", presented="1")

    _assert_token_error(
        response,
        "temporarily_unavailable",
        "Identity provider is temporarily unavailable; retry later.",
        status_code=503,
    )
    # The gate runs after getdel, so the code is already consumed on 503 and the client must restart.
    redis_mock.getdel.assert_awaited_once_with(downstream_mcp_code_key(CODE))
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    store_mock.save_refresh_token.assert_not_called()


def test_refresh_grant_returns_503_and_preserves_token_for_retry(
    client: TestClient,
    store_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    store_mock.get_refresh_token.return_value = {
        "client_id": "claude",
        "user_id": USER_A,
        "server_path": "github",
        "consent_grant_id": "1",
    }
    store_mock.rotate_refresh_token.return_value = store_mock.get_refresh_token.return_value
    authorization_resolver_mock.resolve.side_effect = [
        AuthorizationLookupUnavailableError("idp down"),
        CurrentAuthorization(
            user=Mock(),
            scope_groups=["jarvis-registry-users"],
            scopes=[DownstreamOAuthConstants.PROXY_OPS_SCOPE],
        ),
    ]

    payload = {
        "grant_type": "refresh_token",
        "client_id": "claude",
        "refresh_token": "refresh-1",
    }
    first = client.post(f"/mcp/downstream/oauth/token/{USER_A}/github", data=payload)
    _assert_token_error(
        first,
        "temporarily_unavailable",
        "Identity provider is temporarily unavailable; retry later.",
        status_code=503,
    )
    store_mock.rotate_refresh_token.assert_not_called()

    second = client.post(f"/mcp/downstream/oauth/token/{USER_A}/github", data=payload)
    assert second.status_code == 200
    assert "access_token" in second.json()
    store_mock.rotate_refresh_token.assert_awaited_once()


def _authorize(client: TestClient):
    return client.get(
        f"/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "code_challenge": "abc"},
        follow_redirects=False,
    )


def test_authorize_rejects_user_without_live_proxy_ops_before_upstream_flow(
    client: TestClient,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    authorization_resolver_mock.resolve.return_value = CurrentAuthorization(
        user=Mock(), scope_groups=["jarvis-registry-readers"], scopes=["user-read"]
    )

    response = _authorize(client)

    assert response.status_code == 403
    assert response.json() == MISSING_PROXY_OPS_DETAIL
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_authorize_uses_live_proxy_ops_when_session_lacks_it(
    client: TestClient,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    """Regression: dashboard sessions never carry mcp-proxy-ops; the live lookup must grant it."""
    assert DownstreamOAuthConstants.PROXY_OPS_SCOPE not in _session_user()["scopes"]

    response = _authorize(client)

    assert response.status_code == 307
    assert response.headers["location"] == "https://github.com/login/oauth/authorize?x=1"
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_called_once()


@pytest.mark.parametrize(
    ("error", "status_code", "detail"),
    [
        (UserNoLongerAuthorizedError("offboarded"), 403, MISSING_PROXY_OPS_DETAIL),
        (AuthorizationLookupUnavailableError("idp down"), 503, IDP_UNAVAILABLE_DETAIL),
    ],
)
def test_authorize_maps_resolver_errors(
    client: TestClient,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
    error: Exception,
    status_code: int,
    detail: dict,
) -> None:
    authorization_resolver_mock.resolve.side_effect = error

    response = _authorize(client)

    assert response.status_code == status_code
    assert response.json() == detail
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_invalid_authorization_code_does_not_call_authorization_resolver(
    client: TestClient,
    redis_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    redis_mock.getdel.return_value = None

    response = client.post(
        f"/mcp/downstream/oauth/token/{USER_A}/github",
        data={
            "grant_type": "authorization_code",
            "code": "forged-code",
            "client_id": "claude",
            "code_verifier": VERIFIER,
            "redirect_uri": "http://localhost:33418/cb",
        },
    )

    _assert_token_error(response, "invalid_grant", "invalid or expired code")
    authorization_resolver_mock.resolve.assert_not_called()


def test_read_only_code_consent_approval_rejects_without_granting_consent(
    client: TestClient,
    pending_consent_store: Mock,
    consent_store_mock: Mock,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    authorization_resolver_mock.resolve.return_value = CurrentAuthorization(
        user=Mock(), scope_groups=["jarvis-registry-readers"], scopes=["user-read"]
    )
    pending_consent_store.pending["code-nonce"] = _downstream_consent(USER_A)

    response = client.post("/mcp/consent/downstream", json={"nonce": "code-nonce"})

    assert response.status_code == 403
    assert response.json() == MISSING_PROXY_OPS_DETAIL
    consent_store_mock.grant_client_consent.assert_not_called()
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


@pytest.mark.parametrize(
    ("error", "status_code", "detail"),
    [
        (UserNoLongerAuthorizedError("offboarded"), 403, MISSING_PROXY_OPS_DETAIL),
        (AuthorizationLookupUnavailableError("idp down"), 503, IDP_UNAVAILABLE_DETAIL),
    ],
)
def test_code_consent_approval_maps_resolver_errors(
    client: TestClient,
    pending_consent_store: Mock,
    consent_store_mock: Mock,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
    error: Exception,
    status_code: int,
    detail: dict,
) -> None:
    authorization_resolver_mock.resolve.side_effect = error
    pending_consent_store.pending["code-nonce"] = _downstream_consent(USER_A)

    response = client.post("/mcp/consent/downstream", json={"nonce": "code-nonce"})

    assert response.status_code == status_code
    assert response.json() == detail
    consent_store_mock.grant_client_consent.assert_not_called()
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_not_called()


def test_code_consent_approval_without_session_proxy_ops_looks_up_once(
    client: TestClient,
    pending_consent_store: Mock,
    consent_store_mock: Mock,
    mcp_service_mock: Mock,
    authorization_resolver_mock: Mock,
) -> None:
    """Regression: approval succeeds on a real dashboard session with a single IdP lookup."""
    assert DownstreamOAuthConstants.PROXY_OPS_SCOPE not in _session_user()["scopes"]
    pending_consent_store.pending["code-nonce"] = _downstream_consent(USER_A)

    response = client.post("/mcp/consent/downstream", json={"nonce": "code-nonce"})

    assert response.status_code == 200
    assert response.json() == {"redirect_url": "https://github.com/login/oauth/authorize?x=1"}
    authorization_resolver_mock.resolve.assert_awaited_once_with(USER_A)
    consent_store_mock.grant_client_consent.assert_awaited_once_with(USER_A, "claude")
    mcp_service_mock.oauth_service.initiate_oauth_flow.assert_called_once()

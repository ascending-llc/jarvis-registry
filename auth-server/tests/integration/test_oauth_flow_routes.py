"""
Integration tests for OAuth 2.0 Device Flow and Dynamic Client Registration.

Tests:
- RFC 7591 (OAuth 2.0 Dynamic Client Registration)
- RFC 8628 (OAuth 2.0 Device Authorization Grant)

Note: All OAuth endpoints are served under /auth prefix when AUTH_SERVER_API_PREFIX=/auth.
"""

import base64
import hashlib
import html
import json
import logging
import secrets
import time
from collections.abc import Iterator
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer
from redis.exceptions import RedisError

from auth_server.core.config import settings
from auth_server.core.cookies import CONSENT_NONCE_COOKIE_NAME, TEMP_SESSION_COOKIE_NAME
from auth_server.deps import (
    get_auth_provider,
    get_group_service,
    get_identity_service,
    get_oauth2_config,
    get_token_grant_service,
)
from auth_server.providers.factory import _create_entra_provider
from auth_server.routes.consent_templates import render_device_server_error_page
from auth_server.routes.oauth_flow import DEVICE_CODE_GRANT_TYPE, generate_user_code
from auth_server.services.token_grant_service import TokenGrantService
from registry_pkgs.core.client_categories import (
    CLAUDE_DESKTOP_CLIENT_ID,
    CLAUDE_DESKTOP_REDIRECT_URI,
    REGISTRY_CLI_CLIENT_ID,
)
from registry_pkgs.core.consent_store import PENDING_CONSENT_TTL_SECONDS
from registry_pkgs.core.jwt_tokens import MintedManagedAgentToken
from registry_pkgs.core.jwt_utils import decode_jwt, decode_jwt_unverified
from tests.conftest import (
    make_stub_authorization_resolver,
    make_stub_group_service,
    test_consent_store,
    test_pending_consent_store,
)
from tests.support.auth_provider import _mock_entra_provider
from tests.support.oauth_state_store import (
    authorization_codes_storage,
    device_codes_storage,
    refresh_tokens_storage,
    registered_clients,
    test_oauth_state_store,
    user_codes_storage,
)

API_PREFIX = "/auth"
REGISTRY_MAX_RETURN_PATH_LENGTH = 2048
COOKIE_NAME_VALUE_LIMIT = 4096

OAUTH2_CONFIG = {
    "providers": {
        "entra": {
            "enabled": True,
            "client_id": "entra-provider-client",
            "client_secret": "entra-provider-secret",
            "response_type": "code",
            "grant_type": "authorization_code",
            "scopes": ["openid", "profile", "email"],
            "auth_url": "https://login.microsoftonline.com/authorize",
            "token_url": "https://login.microsoftonline.com/token",
            "user_info_url": "https://graph.microsoft.com/oidc/userinfo",
            "username_claim": "preferred_username",
            "email_claim": "email",
            "name_claim": "name",
            "groups_claim": "groups",
        },
    }
}


@pytest.fixture(autouse=True)
def configure_oauth_flow_client(test_client: TestClient) -> Iterator[None]:
    # Exercise the client's cookie jar across login, callback and consent.
    if settings.session_cookie_secure:
        test_client.base_url = "https://testserver"
    yield
    test_client.app.dependency_overrides.pop(get_auth_provider, None)
    test_client.app.dependency_overrides.pop(get_oauth2_config, None)
    test_client.app.dependency_overrides.pop(get_identity_service, None)
    test_client.app.dependency_overrides.pop(get_token_grant_service, None)


def _cookies_from_response(response: httpx2.Response) -> SimpleCookie:
    cookies = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookies.load(header)
    return cookies


def _configure_oauth2(test_client: TestClient) -> None:
    test_client.app.dependency_overrides[get_oauth2_config] = lambda: OAUTH2_CONFIG


def _desktop_login_params() -> dict[str, str]:
    return {
        "client_id": CLAUDE_DESKTOP_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": CLAUDE_DESKTOP_REDIRECT_URI,
        "code_challenge": "desktop-challenge",
        "code_challenge_method": "S256",
        "scope": "mcp-proxy-ops",
        "state": "desktop-state",
    }


def _configure_identity_service(test_client: TestClient, user_id: str = "user-123") -> Mock:
    """Stub callback identity resolution and keep token grants on the test stores."""
    identity_service = Mock()
    identity_service.resolve_or_provision = AsyncMock(return_value=SimpleNamespace(id=user_id))
    test_client.app.dependency_overrides[get_identity_service] = lambda: identity_service
    test_client.app.dependency_overrides[get_group_service] = make_stub_group_service
    test_client.app.dependency_overrides[get_token_grant_service] = lambda: TokenGrantService(
        test_oauth_state_store, test_consent_store, make_stub_authorization_resolver()
    )
    return identity_service


async def _seed_legacy_client_without_device_grant() -> None:
    await test_oauth_state_store.save_client(
        "legacy-client",
        {
            "client_id": "legacy-client",
            "client_name": "Legacy Client",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )


def _start_device_flow(
    test_client: TestClient,
    *,
    client_id: str = "jarvis-registry-cli",
    scope: str | None = "skills-read",
) -> dict[str, str | int]:
    data = {"client_id": client_id}
    if scope is not None:
        data["scope"] = scope

    response = test_client.post(f"{API_PREFIX}/oauth2/device/code", data=data)
    assert response.status_code == 200
    return response.json()


def _approve_device_directly(device_code: str, resolved_scope: str = "skills-read") -> None:
    device_data = dict(device_codes_storage[device_code])
    device_data["status"] = "approved"
    device_data["mapped_user"] = {
        "username": "test-user",
        "email": "test@example.com",
        "name": "Test User",
        "idp_id": "idp-123",
        "groups": ["registry-users"],
        "user_id": "user-123",
        "provider": "entra",
    }
    device_data["resolved_scope"] = [resolved_scope]
    device_codes_storage[device_code] = device_data


@pytest.mark.integration
@pytest.mark.device_flow
class TestDynamicClientRegistration:
    """Integration tests for RFC 7591 Dynamic Client Registration."""

    def test_register_client_excludes_device_grant_by_default(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={"redirect_uris": ["https://example.com/callback"]},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["client_id"].startswith("mcp-client-")
        assert data["grant_types"] == ["authorization_code", "refresh_token"]
        assert DEVICE_CODE_GRANT_TYPE not in data["grant_types"]
        assert data["response_types"] == ["code"]
        assert data["token_endpoint_auth_method"] == "none"
        assert data["client_id"] in registered_clients

    def test_register_client_strips_requested_device_grant(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["authorization_code", DEVICE_CODE_GRANT_TYPE],
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["grant_types"] == ["authorization_code"]
        assert DEVICE_CODE_GRANT_TYPE not in data["grant_types"]

    def test_register_client_full_metadata_persists_declared_grant_types(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "client_name": "Test MCP Client",
                "client_uri": "https://example.com",
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "scope": "mcp-proxy-ops",
                "contacts": ["admin@example.com"],
                "token_endpoint_auth_method": "client_secret_post",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["client_name"] == "Test MCP Client"
        assert data["grant_types"] == ["authorization_code"]
        assert registered_clients[data["client_id"]]["grant_types"] == ["authorization_code"]
        assert data["token_endpoint_auth_method"] == "client_secret_post"
        assert data["scope"] == "mcp-proxy-ops"

    def test_register_client_rejects_unsupported_grant_types_without_persisting(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        existing_client_ids = set(registered_clients)

        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["client_credentials"],
            },
        )

        assert response.status_code == 400
        assert response.json() == {
            "error": "invalid_client_metadata",
            "error_description": "none of the requested grant_types are supported",
        }
        assert set(registered_clients) == existing_client_ids

    def test_registered_authorization_code_client_cannot_start_device_flow(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        registration = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["authorization_code"],
            },
        )
        assert registration.status_code == 200
        client_id = registration.json()["client_id"]

        response = test_client.post(
            f"{API_PREFIX}/oauth2/device/code",
            data={"client_id": client_id},
        )

        assert response.status_code == 400
        assert response.json() == {
            "error": "unauthorized_client",
            "error_description": "client is not registered for the device_code grant type",
        }

    def test_register_client_preserves_scope_outside_category_ceiling(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={"redirect_uris": ["https://example.com/callback"], "scope": "registry-admin"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["scope"] == "registry-admin"
        assert registered_clients[data["client_id"]]["scope"] == "registry-admin"

    def test_register_client_preserves_whitespace_only_scope(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={"redirect_uris": ["https://example.com/callback"], "scope": "   "},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["scope"] == "   "
        assert registered_clients[data["client_id"]]["scope"] == "   "

    def test_register_client_substitutes_unsupported_auth_method_with_none(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        """client_secret_basic (and any other unsupported method) is downgraded to 'none'."""
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "token_endpoint_auth_method": "client_secret_basic",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["token_endpoint_auth_method"] == "none"
        assert registered_clients[data["client_id"]]["token_endpoint_auth_method"] == "none"

    def test_registration_store_failure_is_wrapped_as_500(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        with patch.object(test_oauth_state_store, "save_client", side_effect=RuntimeError("store unavailable")):
            response = test_client.post(
                f"{API_PREFIX}/oauth2/register",
                json={"redirect_uris": ["https://example.com/callback"]},
            )

        assert response.status_code == 500
        assert response.json() == {"detail": "Client registration failed"}

    @pytest.mark.parametrize(
        "bad_uri",
        [
            "http://example.com/cb",
            "https://10.0.0.1/cb",
            "https://example.com/cb#frag",
            "javascript:alert(1)",
            "data:text/html;base64,PHNjcmlwdD4=",
        ],
    )
    def test_register_with_unsafe_redirect_uri_rejected(
        self,
        test_client: TestClient,
        clear_device_storage,
        bad_uri: str,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={"client_name": "Unsafe", "redirect_uris": [bad_uri]},
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.integration
@pytest.mark.device_flow
class TestA2ADynamicClientRegistration:
    """Integration tests for A2A Dynamic Client Registration endpoint."""

    def test_register_a2a_client_default(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={"redirect_uris": ["https://example.com/callback"]},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["client_id"].startswith("a2a-client-")
        assert data["grant_types"] == ["authorization_code", "refresh_token"]
        assert DEVICE_CODE_GRANT_TYPE not in data["grant_types"]
        assert data["response_types"] == ["code"]
        assert data["token_endpoint_auth_method"] == "none"
        assert data["scope"] == "a2a-proxy-ops"
        assert data["client_name"] == "A2A Client"
        assert data["client_id"] in registered_clients

    def test_register_a2a_client_strips_requested_device_grant(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["authorization_code", DEVICE_CODE_GRANT_TYPE],
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["grant_types"] == ["authorization_code"]
        assert DEVICE_CODE_GRANT_TYPE not in data["grant_types"]

    def test_register_a2a_client_full_metadata(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={
                "client_name": "My A2A Agent",
                "client_uri": "https://example.com",
                "redirect_uris": ["https://example.com/callback"],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "scope": "a2a-proxy-ops",
                "contacts": ["admin@example.com"],
                "token_endpoint_auth_method": "client_secret_post",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["client_id"].startswith("a2a-client-")
        assert data["client_name"] == "My A2A Agent"
        assert data["grant_types"] == ["authorization_code"]
        assert registered_clients[data["client_id"]]["grant_types"] == ["authorization_code"]
        assert data["token_endpoint_auth_method"] == "client_secret_post"
        assert data["scope"] == "a2a-proxy-ops"

    def test_register_a2a_client_substitutes_unsupported_auth_method(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={
                "redirect_uris": ["https://example.com/callback"],
                "token_endpoint_auth_method": "client_secret_basic",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["token_endpoint_auth_method"] == "none"
        assert registered_clients[data["client_id"]]["token_endpoint_auth_method"] == "none"

    def test_register_a2a_client_preserves_requested_scope(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={"redirect_uris": ["https://example.com/callback"], "scope": "mcp-proxy-ops"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["scope"] == "mcp-proxy-ops"
        assert registered_clients[data["client_id"]]["scope"] == "mcp-proxy-ops"

    @pytest.mark.parametrize(
        "bad_uri",
        [
            "http://example.com/cb",
            "https://10.0.0.1/cb",
            "https://example.com/cb#frag",
            "javascript:alert(1)",
            "data:text/html;base64,PHNjcmlwdD4=",
        ],
    )
    def test_register_a2a_with_unsafe_redirect_uri_rejected(
        self,
        test_client: TestClient,
        clear_device_storage,
        bad_uri: str,
    ):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register/a2a",
            json={"client_name": "Unsafe", "redirect_uris": [bad_uri]},
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_redirect_uri"

    def test_mcp_register_still_produces_mcp_prefix(self, test_client: TestClient, clear_device_storage):
        """Regression: root /oauth2/register still generates mcp-client-* IDs."""
        response = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={"redirect_uris": ["https://example.com/callback"]},
        )

        assert response.status_code == 200
        assert response.json()["client_id"].startswith("mcp-client-")

    def test_a2a_discovery_registration_and_token_scope_closed_loop(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        _configure_identity_service(test_client)
        discovery = test_client.get("/.well-known/oauth-authorization-server/a2a")
        assert discovery.status_code == 200

        registration_path = discovery.json()["registration_endpoint"].removeprefix("http://localhost:8888")
        redirect_uri = "https://a2a.example.com/callback"
        registration = test_client.post(registration_path, json={"redirect_uris": [redirect_uri]})
        assert registration.status_code == 200
        client_id = registration.json()["client_id"]

        authorization_codes_storage["a2a-auth-code"] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "expires_at": int(time.time()) + 600,
            "user_info": {"user_id": "user-123", "username": "a2a-user", "groups": ["registry-users"]},
            "resolved_scope": ["a2a-proxy-ops", "mcp-proxy-ops"],
        }
        token_response = test_client.post(
            discovery.json()["token_endpoint"].removeprefix("http://localhost:8888"),
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": "a2a-auth-code",
                "redirect_uri": redirect_uri,
            },
        )

        assert token_response.status_code == 200
        token_data = token_response.json()
        assert token_data["scope"] == "a2a-proxy-ops"
        assert decode_jwt_unverified(token_data["access_token"])["scope"] == "a2a-proxy-ops"
        assert refresh_tokens_storage[token_data["refresh_token"]]["scope"] == "a2a-proxy-ops"


@pytest.mark.integration
@pytest.mark.oauth_flow
@pytest.mark.parametrize(
    "path",
    ["/oauth2/login/keycloak", "/oauth2/login/cognito", "/oauth2/callback/keycloak", "/oauth2/callback/cognito"],
)
def test_removed_providers_are_rejected_by_path_validation(test_client: TestClient, path: str):
    response = test_client.get(f"{API_PREFIX}{path}", follow_redirects=False)

    assert response.status_code == 422


@pytest.mark.integration
@pytest.mark.oauth_flow
@pytest.mark.parametrize("provider", ["google", "entra"])
def test_provider_logout_route_is_removed(test_client: TestClient, provider: str) -> None:
    response = test_client.get(
        f"{API_PREFIX}/oauth2/logout/{provider}",
        params={"redirect_uri": "https://attacker.example/x"},
        follow_redirects=False,
    )

    assert response.status_code == 404
    assert "location" not in response.headers


@pytest.mark.integration
@pytest.mark.oauth_flow
def test_registry_login_round_trips_a_full_length_callback(test_client: TestClient) -> None:
    _configure_oauth2(test_client)
    _configure_identity_service(test_client)
    provider = _mock_entra_provider({"groups": ["jarvis-registry-admin"]})
    test_client.app.dependency_overrides[get_auth_provider] = lambda: provider

    # A repeated filler string would compress away in the signed cookie.
    code = base64.urlsafe_b64encode(hashlib.shake_256(b"test-code").digest(REGISTRY_MAX_RETURN_PATH_LENGTH)).decode()
    target = f"/api/v1/mcp/demo/oauth/callback?state=test%2Bstate&code={code}"[:REGISTRY_MAX_RETURN_PATH_LENGTH]
    payload = json.dumps({"nonce": "registry-login-nonce", "next": target})
    client_state = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    redirect_uri = f"{settings.registry_url}/redirect"
    login = test_client.get(
        f"{API_PREFIX}/oauth2/login/entra",
        params={
            "client_id": settings.registry_app_name,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": "registry-challenge",
            "code_challenge_method": "S256",
            "resource": settings.registry_url,
            "state": client_state,
        },
        follow_redirects=False,
    )
    assert login.status_code == 302
    assert len(TEMP_SESSION_COOKIE_NAME) + len(login.cookies[TEMP_SESSION_COOKIE_NAME]) <= COOKIE_NAME_VALUE_LIMIT
    provider_state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    assert len(provider_state) <= 64

    callback = f"{API_PREFIX}/oauth2/callback/entra"
    with patch(
        "auth_server.routes.oauth_flow.exchange_code_for_token", return_value={"access_token": "test"}
    ) as exchange:
        invalid = test_client.get(callback, params={"code": "test", "state": client_state}, follow_redirects=False)
        assert invalid.status_code == 400
        exchange.assert_not_awaited()
        result = test_client.get(callback, params={"code": "test", "state": provider_state}, follow_redirects=False)

    assert result.status_code == 302
    destination = urlsplit(result.headers["location"])
    assert destination._replace(query="").geturl() == redirect_uri
    assert parse_qs(destination.query)["state"] == [client_state]
    exchange.assert_awaited_once()


@pytest.mark.integration
@pytest.mark.oauth_flow
def test_registry_login_exchanges_issued_code_with_pkce(test_client: TestClient) -> None:
    _configure_oauth2(test_client)
    _configure_identity_service(test_client, user_id="dashboard-user")
    test_consent_store.default_client_consent = False
    provider = _mock_entra_provider({"groups": ["jarvis-registry-admin"]})
    test_client.app.dependency_overrides[get_auth_provider] = lambda: provider

    verifier = secrets.token_urlsafe(32)
    client_params = {"client_id": settings.registry_app_name, "redirect_uri": settings.registry_redirect_uri}
    login = test_client.get(
        f"{API_PREFIX}/oauth2/login/entra",
        params={
            **client_params,
            "response_type": "code",
            "code_challenge": create_s256_code_challenge(verifier),
            "code_challenge_method": "S256",
            "resource": settings.registry_url,
            "state": "dashboard-state",
        },
        follow_redirects=False,
    )
    assert login.status_code == 302
    provider_state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]

    with patch("auth_server.routes.oauth_flow.exchange_code_for_token", return_value={"access_token": "idp-token"}):
        callback = test_client.get(
            f"{API_PREFIX}/oauth2/callback/entra",
            params={"code": "provider-code", "state": provider_state},
            follow_redirects=False,
        )
    assert callback.status_code == 302
    destination = urlsplit(callback.headers["location"])
    assert destination._replace(query="").geturl() == settings.registry_redirect_uri
    params = parse_qs(destination.query)
    assert params["state"] == ["dashboard-state"]
    code = params["code"][0]

    token = test_client.post(
        f"{API_PREFIX}/oauth2/token",
        data={
            **client_params,
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_secret": settings.registry_client_secret,
        },
    )
    assert token.status_code == 200
    claims = decode_jwt(token.json()["access_token"], settings.jwt_public_key, settings.jwt_issuer)
    assert claims["sub"] == claims["user_id"] == "dashboard-user"
    assert claims["client_id"] == settings.registry_app_name
    assert code not in authorization_codes_storage


@pytest.mark.integration
@pytest.mark.oauth_flow
class TestStaticPublicClientLogin:
    @pytest.mark.parametrize("forwarded_proto", [None, "http", "https"])
    def test_login_cookie_policy_is_independent_of_proxy_headers(
        self, test_client: TestClient, forwarded_proto: str | None
    ) -> None:
        _configure_oauth2(test_client)
        response = test_client.get(
            f"http://testserver{API_PREFIX}/oauth2/login/entra",
            params=_desktop_login_params(),
            headers={"X-Forwarded-Proto": forwarded_proto} if forwarded_proto else {},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        assert response.headers["X-Frame-Options"] == "DENY"
        cookie = _cookies_from_response(response)[TEMP_SESSION_COOKIE_NAME]
        assert bool(cookie["secure"]) is settings.session_cookie_secure
        assert cookie["max-age"] == str(settings.oauth_session_ttl_seconds)

    @pytest.mark.parametrize("port", [47280, 51234])
    def test_desktop_login_without_registered_clients_redirects_to_idp(
        self, test_client: TestClient, clear_device_storage: None, port: int
    ) -> None:
        _configure_oauth2(test_client)
        registered_clients.clear()
        params = _desktop_login_params()
        params["redirect_uri"] = f"http://127.0.0.1:{port}/callback"

        response = test_client.get(f"{API_PREFIX}/oauth2/login/entra", params=params, follow_redirects=False)

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location._replace(query="").geturl() == OAUTH2_CONFIG["providers"]["entra"]["auth_url"]
        assert parse_qs(location.query)["client_id"] == ["entra-provider-client"]
        assert registered_clients == {}

    async def test_desktop_consent_approval_keeps_callback_secrets_out_of_logs(
        self, test_client: TestClient, clear_device_storage: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        registered_clients.clear()
        nonce = "desktop-approval-nonce"
        client_state = "private-desktop-client-state"
        token_data = {"access_token": "private-idp-access-token", "id_token": "private-idp-id-token"}
        await test_pending_consent_store.save(
            nonce,
            {
                "mapped_user": {"user_id": "user-123", "username": "test-user"},
                "token_data": token_data,
                "resolved_scopes": ["mcp-proxy-ops"],
                "session_data": {
                    "client_id": CLAUDE_DESKTOP_CLIENT_ID,
                    "client_redirect_uri": CLAUDE_DESKTOP_REDIRECT_URI,
                    "client_state": client_state,
                    "code_challenge": "desktop-challenge",
                    "code_challenge_method": "S256",
                },
            },
        )
        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)

        with caplog.at_level(logging.INFO, logger="auth_server.routes.oauth_flow"):
            response = test_client.post(
                f"{API_PREFIX}/oauth2/consent/approve", data={"nonce": nonce}, follow_redirects=False
            )

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location._replace(query="").geturl() == CLAUDE_DESKTOP_REDIRECT_URI
        params = parse_qs(location.query)
        code = params["code"][0]
        assert code
        assert authorization_codes_storage[code]["client_id"] == CLAUDE_DESKTOP_CLIENT_ID
        assert params["state"] == [client_state]
        assert code not in caplog.text
        assert client_state not in caplog.text
        assert all(token not in caplog.text for token in token_data.values())
        assert any(
            record.name == "auth_server.routes.oauth_flow"
            and record.levelno == logging.INFO
            and CLAUDE_DESKTOP_CLIENT_ID in record.getMessage()
            for record in caplog.records
        )

    @pytest.mark.parametrize(
        "client_id, redirect_uri",
        [
            (CLAUDE_DESKTOP_CLIENT_ID, "http://localhost:47280/callback"),
            (CLAUDE_DESKTOP_CLIENT_ID, "http://127.0.0.1:47280/other"),
            (REGISTRY_CLI_CLIENT_ID, CLAUDE_DESKTOP_REDIRECT_URI),
        ],
    )
    async def test_static_client_unregistered_redirect_is_rejected_and_logged_once(
        self,
        test_client: TestClient,
        clear_device_storage: None,
        caplog: pytest.LogCaptureFixture,
        client_id: str,
        redirect_uri: str,
    ) -> None:
        _configure_oauth2(test_client)
        registered_clients.clear()
        params = _desktop_login_params()
        params.update(client_id=client_id, redirect_uri=redirect_uri)

        with caplog.at_level(logging.WARNING, logger="auth_server.routes.oauth_flow"):
            response = test_client.get(f"{API_PREFIX}/oauth2/login/entra", params=params, follow_redirects=False)

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location.path == f"{API_PREFIX}/oauth2/redirect-error-consent"
        nonce = parse_qs(location.query)["nonce"][0]
        pending = await test_pending_consent_store.peek(nonce)
        assert pending is not None
        assert pending["error"] == "invalid_request"
        assert pending["error_description"] == "redirect_uri is not registered for this client"
        assert pending["redirect_uri"] == redirect_uri
        assert pending["client_state"] == "desktop-state"
        assert len(caplog.messages) == 1
        assert client_id in caplog.messages[0]
        assert "invalid_request" in caplog.messages[0]
        assert pending["error_description"] in caplog.messages[0]
        assert redirect_uri in caplog.messages[0]

    @pytest.mark.parametrize(
        "missing_params",
        [
            ("redirect_uri",),
            ("code_challenge",),
            ("code_challenge_method",),
            ("redirect_uri", "code_challenge", "code_challenge_method"),
        ],
    )
    def test_login_missing_parameters_are_named_in_warning(
        self,
        test_client: TestClient,
        caplog: pytest.LogCaptureFixture,
        missing_params: tuple[str, ...],
    ) -> None:
        _configure_oauth2(test_client)
        params = _desktop_login_params()
        for name in missing_params:
            del params[name]

        with caplog.at_level(logging.WARNING, logger="auth_server.routes.oauth_flow"):
            response = test_client.get(f"{API_PREFIX}/oauth2/login/entra", params=params, follow_redirects=False)

        assert response.status_code == 302
        assert parse_qs(urlsplit(response.headers["location"]).query)["error"] == ["invalid_request"]
        assert len(caplog.messages) == 1
        assert CLAUDE_DESKTOP_CLIENT_ID in caplog.messages[0]
        assert all(name in caplog.messages[0] for name in missing_params)
        assert "desktop-challenge" not in caplog.messages[0]

    def test_login_unsupported_pkce_method_is_logged(
        self, test_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        _configure_oauth2(test_client)
        params = _desktop_login_params()
        params["code_challenge_method"] = "plain"

        with caplog.at_level(logging.WARNING, logger="auth_server.routes.oauth_flow"):
            response = test_client.get(f"{API_PREFIX}/oauth2/login/entra", params=params, follow_redirects=False)

        assert response.status_code == 302
        error = parse_qs(urlsplit(response.headers["location"]).query)
        assert error["error"] == ["invalid_request"]
        assert error["error_description"] == ["code_challenge_method must be S256"]
        assert len(caplog.messages) == 1
        assert CLAUDE_DESKTOP_CLIENT_ID in caplog.messages[0]
        assert "plain" in caplog.messages[0]

    def test_desktop_device_authorization_is_rejected(
        self, test_client: TestClient, clear_device_storage: None
    ) -> None:
        registered_clients.clear()

        response = test_client.post(f"{API_PREFIX}/oauth2/device/code", data={"client_id": CLAUDE_DESKTOP_CLIENT_ID})

        assert response.status_code == 400
        assert response.json()["error"] == "unauthorized_client"
        assert device_codes_storage == {}


@pytest.mark.integration
@pytest.mark.oauth_flow
class TestLoginRedirectErrorConsent:
    async def test_client_without_authorization_code_uses_consent_detour(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        _configure_oauth2(test_client)
        redirect_uri = "http://localhost:43123/callback"
        registration = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": [redirect_uri],
                "grant_types": [DEVICE_CODE_GRANT_TYPE, "refresh_token"],
            },
        )
        assert registration.status_code == 200
        client_id = registration.json()["client_id"]

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "state": "client-state",
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        nonce = response.headers["location"].split("nonce=", maxsplit=1)[1]
        assert await test_pending_consent_store.peek(nonce) == {
            "flow_type": "redirect_error",
            "redirect_uri": redirect_uri,
            "error": "unauthorized_client",
            "error_description": "client is not authorized for authorization_code",
            "client_state": "client-state",
        }

    def test_client_without_authorization_code_and_untrusted_redirect_returns_json_error(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        _configure_oauth2(test_client)
        redirect_uri = "https://example.com/callback"
        registration = test_client.post(
            f"{API_PREFIX}/oauth2/register",
            json={
                "redirect_uris": [redirect_uri],
                "grant_types": [DEVICE_CODE_GRANT_TYPE, "refresh_token"],
            },
        )
        assert registration.status_code == 200

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": registration.json()["client_id"],
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert response.json() == {
            "error": "unauthorized_client",
            "error_description": "client is not authorized for authorization_code",
        }
        assert test_pending_consent_store.pending == {}

    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "http://127.0.0.1:43123/callback",
            "http://localhost:43123/callback",
            "https://vscode.dev/redirect",
            "http://localhost:8888/api/mcp/jarvis_registry/oauth/callback",
        ],
    )
    async def test_unknown_client_safe_redirect_uses_consent_detour(
        self,
        test_client: TestClient,
        clear_device_storage,
        redirect_uri: str,
    ) -> None:
        _configure_oauth2(test_client)

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": "unknown-client",
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "state": "client-state",
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert "/oauth2/redirect-error-consent?nonce=" in response.headers["location"]
        nonce = response.headers["location"].split("nonce=", maxsplit=1)[1]
        assert await test_pending_consent_store.peek(nonce) == {
            "flow_type": "redirect_error",
            "redirect_uri": redirect_uri,
            "error": "invalid_client",
            "error_description": "Unknown client_id",
            "client_state": "client-state",
        }

    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "https://vscode.dev/redirect/extra",
            "https://evil.example.com/callback",
        ],
    )
    def test_unknown_client_unsafe_redirect_keeps_json_error(
        self,
        test_client: TestClient,
        clear_device_storage,
        redirect_uri: str,
    ) -> None:
        _configure_oauth2(test_client)

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": "unknown-client",
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert response.json() == {
            "error": "invalid_client",
            "error_description": "Unknown client_id",
        }
        assert test_pending_consent_store.pending == {}

    @pytest.mark.parametrize("client_id", ["mcp-client-test", settings.registry_app_name], ids=["dcr", "registry"])
    async def test_known_client_unregistered_safe_redirect_uses_same_consent_detour(
        self,
        test_client: TestClient,
        clear_device_storage: None,
        client_id: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _configure_oauth2(test_client)
        redirect_uri = "http://localhost:43123/different-path?code=private-code"

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location.path == f"{API_PREFIX}/oauth2/redirect-error-consent"
        assert "private-code" not in caplog.text
        assert not authorization_codes_storage
        nonce = parse_qs(location.query)["nonce"][0]
        pending = await test_pending_consent_store.peek(nonce)
        assert pending is not None
        assert pending["redirect_uri"] == redirect_uri
        assert pending["error"] == "invalid_request"
        assert pending["error_description"] == "redirect_uri is not registered for this client"

    @pytest.mark.parametrize("client_id", ["mcp-client-test", settings.registry_app_name], ids=["dcr", "registry"])
    def test_known_client_unregistered_unsafe_redirect_keeps_json_error(
        self,
        test_client: TestClient,
        clear_device_storage: None,
        client_id: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _configure_oauth2(test_client)

        response = test_client.get(
            f"{API_PREFIX}/oauth2/login/entra",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": "https://attacker.example/cb\n?code=private-code#private-fragment",
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert response.json() == {
            "error": "invalid_request",
            "error_description": "redirect_uri is not registered for this client",
        }
        assert "location" not in response.headers
        assert TEMP_SESSION_COOKIE_NAME not in _cookies_from_response(response)
        assert not authorization_codes_storage
        assert test_pending_consent_store.pending == {}
        expected = settings.registry_redirect_uri if client_id == settings.registry_app_name else None
        assert f"redirect_uri='https://attacker.example/cb\\n' expected_redirect_uri={expected!r}" in "".join(
            caplog.messages
        )
        assert "private-" not in caplog.text


@pytest.mark.integration
@pytest.mark.device_flow
class TestDeviceFlowRoutes:
    """Integration tests for RFC 8628 Device Authorization Grant endpoints."""

    def test_generate_user_code_format(self, clear_device_storage):
        user_code = generate_user_code()

        assert len(user_code) == 9
        assert user_code[4] == "-"
        assert "O" not in user_code
        assert "0" not in user_code
        assert "I" not in user_code
        assert "1" not in user_code
        assert user_code.replace("-", "").isalnum()
        assert user_code.replace("-", "").isupper()

    def test_device_authorization_success(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(
            f"{API_PREFIX}/oauth2/device/code",
            data={"client_id": "jarvis-registry-cli", "scope": "skills-read"},
        )

        assert response.status_code == 200
        data = response.json()
        assert "device_code" in data
        assert "user_code" in data
        assert "verification_uri" in data
        assert "verification_uri_complete" in data
        assert data["expires_in"] == 900
        assert data["interval"] == 5
        assert data["verification_uri"] == "http://localhost:8888/auth/oauth2/device/verify"
        assert data["user_code"] in data["verification_uri_complete"]

        stored = device_codes_storage[data["device_code"]]
        assert stored["scope"] == "skills-read"
        assert stored["mapped_user"] is None
        assert stored["resolved_scope"] is None
        assert "token" not in stored

    @pytest.mark.parametrize("client_id", ["mcp-client-legacy-device", "a2a-client-legacy-device"])
    async def test_device_authorization_rejects_preexisting_dcr_client_with_device_grant(
        self,
        test_client: TestClient,
        clear_device_storage,
        client_id: str,
    ):
        await test_oauth_state_store.save_client(
            client_id,
            {
                "client_id": client_id,
                "client_name": "Legacy DCR Client",
                "grant_types": ["authorization_code", "refresh_token", DEVICE_CODE_GRANT_TYPE],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )

        response = test_client.post(f"{API_PREFIX}/oauth2/device/code", data={"client_id": client_id})

        assert response.status_code == 400
        assert response.json()["error"] == "unauthorized_client"
        assert device_codes_storage == {}
        assert user_codes_storage == {}

    async def test_device_authorization_rejects_client_without_device_grant(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        await _seed_legacy_client_without_device_grant()

        response = test_client.post(f"{API_PREFIX}/oauth2/device/code", data={"client_id": "legacy-client"})

        assert response.status_code == 400
        assert response.json()["error"] == "unauthorized_client"

    def test_device_authorization_unknown_client(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(f"{API_PREFIX}/oauth2/device/code", data={"client_id": "unknown-client"})

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client"

    def test_device_authorization_cli_without_seed(self, test_client: TestClient, clear_device_storage):
        """CLI client succeeds via static metadata without Redis seed."""
        response = test_client.post(
            f"{API_PREFIX}/oauth2/device/code",
            data={"client_id": "jarvis-registry-cli", "scope": "skills-read"},
        )

        assert response.status_code == 200
        data = response.json()
        assert "device_code" in data
        assert "user_code" in data

    async def test_cli_device_flow_and_refresh_keep_skills_read_scope(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        identity_service = _configure_identity_service(test_client)
        device_data = _start_device_flow(
            test_client,
            client_id="jarvis-registry-cli",
            scope="skills-read",
        )
        nonce = "cli-device-consent-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": device_data["device_code"],
                "mapped_user": {
                    "username": "test-user",
                    "email": "test@example.com",
                    "name": "Test User",
                    "idp_id": "idp-123",
                    "groups": ["registry-users"],
                    "user_id": "user-123",
                },
                "resolved_scopes": ["skills-read"],
                "session_data": {"client_id": "jarvis-registry-cli"},
            },
        )
        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)
        approval = test_client.post(f"{API_PREFIX}/oauth2/consent/approve", data={"nonce": nonce})

        assert approval.status_code == 200
        assert device_codes_storage[device_data["device_code"]]["status"] == "approved"
        grant_id = await test_consent_store.get_client_grant_id("user-123", "jarvis-registry-cli")
        assert grant_id is not None
        assert device_codes_storage[device_data["device_code"]]["consent_grant_id"] == grant_id

        token_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": device_data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert token_response.status_code == 200
        first_token = token_response.json()
        assert first_token["scope"] == "skills-read"
        assert decode_jwt_unverified(first_token["access_token"])["scope"] == "skills-read"
        assert first_token["refresh_token"] in refresh_tokens_storage
        assert refresh_tokens_storage[first_token["refresh_token"]]["consent_grant_id"] == grant_id
        assert "jarvis-registry-cli" not in registered_clients

        refresh_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": first_token["refresh_token"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert refresh_response.status_code == 200
        refreshed_token = refresh_response.json()
        assert refreshed_token["scope"] == "skills-read"
        assert decode_jwt_unverified(refreshed_token["access_token"])["scope"] == "skills-read"
        assert first_token["refresh_token"] not in refresh_tokens_storage
        assert refresh_tokens_storage[refreshed_token["refresh_token"]]["scope"] == "skills-read"
        identity_service.resolve_or_provision.assert_not_awaited()

    def test_cli_authorization_code_grant_is_rejected(
        self,
        test_client: TestClient,
        clear_device_storage,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        authorization_codes_storage["cli-auth-code"] = {
            "client_id": "jarvis-registry-cli",
            "redirect_uri": "http://localhost/callback",
            "expires_at": int(time.time()) + 600,
            "user_info": {"username": "test-user", "groups": []},
            "resolved_scope": ["skills-read"],
        }

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "jarvis-registry-cli",
                "code": "cli-auth-code",
                "redirect_uri": "http://localhost/callback",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "unauthorized_client"
        assert "cli-auth-code" in authorization_codes_storage
        assert any(
            "jarvis-registry-cli" in message and "authorization_code" in message and "unauthorized_client" in message
            for message in caplog.messages
        )
        assert "cli-auth-code" not in caplog.text

    def test_device_verify_entry_without_user_code_renders_entry_form(self, test_client: TestClient):
        response = test_client.get(f"{API_PREFIX}/oauth2/device/verify")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Enter your device code" in response.text
        assert 'name="user_code"' in response.text

    def test_device_verify_entry_with_valid_user_code_renders_confirm_page(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        data = _start_device_flow(test_client)

        response = test_client.get(f"{API_PREFIX}/oauth2/device/verify", params={"user_code": data["user_code"]})

        assert response.status_code == 200
        assert "Does this match your device?" in response.text
        assert data["user_code"] in response.text

    def test_device_verify_entry_accepts_typed_code_without_dash(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        data = _start_device_flow(test_client)
        typed_code = str(data["user_code"]).replace("-", "").lower()

        response = test_client.get(f"{API_PREFIX}/oauth2/device/verify", params={"user_code": typed_code})

        assert response.status_code == 200
        assert data["user_code"] in response.text

    def test_device_verify_entry_with_invalid_code_renders_error(self, test_client: TestClient, clear_device_storage):
        response = test_client.get(f"{API_PREFIX}/oauth2/device/verify", params={"user_code": "BAD-CODE"})

        assert response.status_code == 400
        assert "This code is invalid or has expired" in response.text

    def test_device_verify_continue_redirects_to_provider(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        _configure_oauth2(test_client)
        data = _start_device_flow(test_client)

        response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["location"].startswith("https://login.microsoftonline.com/authorize?")
        assert (
            "redirect_uri=http%3A%2F%2Flocalhost%3A8888%2Fauth%2Foauth2%2Fcallback%2Fentra"
            in response.headers["location"]
        )

        cookies = _cookies_from_response(response)
        assert TEMP_SESSION_COOKIE_NAME in cookies

    def test_removed_unauthenticated_device_approve_route(self, test_client: TestClient, clear_device_storage):
        response = test_client.post(f"{API_PREFIX}/oauth2/device/approve", json={"user_code": "WDJB-MJHT"})

        assert response.status_code in {404, 405}

    def test_device_token_pending(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "authorization_pending"

    def test_token_route_wraps_unexpected_store_failure(
        self,
        test_client: TestClient,
        clear_device_storage,
    ) -> None:
        with patch.object(test_oauth_state_store, "get_device_code", side_effect=RuntimeError("store unavailable")):
            response = test_client.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": DEVICE_CODE_GRANT_TYPE,
                    "device_code": "device-code",
                    "client_id": "jarvis-registry-cli",
                },
            )

        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error"}

    def test_device_token_denied(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)
        device_codes_storage[data["device_code"]]["status"] = "denied"

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "access_denied"

    def test_device_token_expired(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)
        device_codes_storage[data["device_code"]]["expires_at"] = int(time.time()) - 1

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "expired_token"

    async def test_device_token_client_mismatch(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)
        device_codes_storage[data["device_code"]]["client_id"] = "other-client"

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client"

    @patch("auth_server.services.token_grant_service.mint_managed_agent_token_with_scope")
    def test_device_token_success_mints_refresh_token_and_consumes_device_code(
        self,
        mock_mint_token,
        test_client: TestClient,
        clear_device_storage,
    ):
        mock_mint_token.return_value = MintedManagedAgentToken("mock-access-token", "skills-read")
        _configure_identity_service(test_client)
        data = _start_device_flow(test_client)
        _approve_device_directly(str(data["device_code"]))

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert response.status_code == 200
        token_data = response.json()
        assert token_data["access_token"] == "mock-access-token"
        assert token_data["token_type"] == "Bearer"
        assert token_data["expires_in"] == 3600
        assert token_data["scope"] == "skills-read"
        assert token_data["refresh_token"] in refresh_tokens_storage
        assert refresh_tokens_storage[token_data["refresh_token"]]["scope"] == token_data["scope"]
        assert data["device_code"] not in device_codes_storage
        assert data["user_code"] not in user_codes_storage

        mock_mint_token.assert_called_once()
        assert mock_mint_token.call_args.kwargs["subject"] == "user-123"
        assert mock_mint_token.call_args.kwargs["extra_claims"]["preferred_username"] == "test-user"
        assert mock_mint_token.call_args.kwargs["requested_scopes"] == [token_data["scope"]]
        assert mock_mint_token.call_args.kwargs["extra_claims"]["user_id"] == "user-123"

        second_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )
        assert second_response.status_code == 400
        assert second_response.json()["error"] == "invalid_grant"

    def test_device_token_rejects_when_atomic_consume_loses_the_race(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        """A concurrent poll can still observe status == "approved" via get_device_code, but must
        lose if another poll already won the atomic consume_device_code race."""
        _configure_identity_service(test_client)
        data = _start_device_flow(test_client)
        _approve_device_directly(str(data["device_code"]))

        with patch.object(test_oauth_state_store, "consume_device_code", return_value=None) as mock_consume:
            response = test_client.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": DEVICE_CODE_GRANT_TYPE,
                    "device_code": data["device_code"],
                    "client_id": "jarvis-registry-cli",
                },
            )

        mock_consume.assert_awaited_once_with(data["device_code"])
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"
        assert data["device_code"] in device_codes_storage

    @pytest.mark.parametrize("client_id", ["mcp-client-legacy-device", "a2a-client-legacy-device"])
    async def test_device_token_rejects_preexisting_dcr_client_with_device_grant(
        self, test_client: TestClient, clear_device_storage: None, client_id: str
    ) -> None:
        """A DCR client registered before AS-2090 with device_code is rejected at the token endpoint."""
        await test_oauth_state_store.save_client(
            client_id,
            {
                "client_id": client_id,
                "grant_types": ["authorization_code", "refresh_token", DEVICE_CODE_GRANT_TYPE],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        await test_oauth_state_store.save_device_code(
            "legacy-device-code",
            {
                "client_id": client_id,
                "status": "approved",
                "expires_at": int(time.time()) + 600,
                "mapped_user": {"user_id": "user-123", "username": "test-user", "groups": []},
                "resolved_scope": ["mcp-proxy-ops"],
            },
            600,
        )

        response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": "legacy-device-code",
                "client_id": client_id,
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "unauthorized_client"
        assert "legacy-device-code" in device_codes_storage

        # Even without a stored device_code, client/category policy rejects before touching device state.
        missing_code_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": "nonexistent-device-code",
                "client_id": client_id,
            },
        )
        assert missing_code_response.status_code == 400
        assert missing_code_response.json()["error"] == "unauthorized_client"


@pytest.mark.integration
@pytest.mark.device_flow
class TestDeviceFlowCallbackAndConsent:
    """Tests for the real IdP callback and client consent gate in device flow."""

    @pytest.mark.parametrize("membership", ["configured", "unknown", "empty", "outage"])
    def test_callback_grants_scopes_only_for_configured_entra_membership(
        self, test_client: TestClient, clear_device_storage, membership: str
    ) -> None:
        """Use the real provider and scope mapper; mock only IdP verification/HTTP and storage."""
        _configure_oauth2(test_client)
        _configure_identity_service(test_client)
        provider = _create_entra_provider(
            OAUTH2_CONFIG["providers"]["entra"]
            | {
                "tenant_id": "tenant",
                "jwks_url": "https://example.com/jwks",
            },
            settings,
        )
        provider._verify_user_info_token = AsyncMock(
            return_value={
                "preferred_username": "test-user",
                "email": "test@example.com",
                "oid": "idp-123",
                "iss": "https://login.microsoftonline.com/tenant/v2.0",
                "sub": "provider-subject-123",
                "xms_edov": True,
                "groups": ["jarvis-registry-admin"],
            }
        )
        test_client.app.dependency_overrides[get_auth_provider] = lambda: provider
        data = _start_device_flow(test_client, scope="servers-read")
        verify_response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )
        session_cookie = verify_response.cookies.get(TEMP_SESSION_COOKIE_NAME)
        state = _extract_state_from_temp_session(session_cookie)
        group_ids = {
            "configured": [settings.jarvis_registry_admin_group_object_id],
            "unknown": ["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
            "empty": [],
            "outage": [],
        }[membership]
        response = httpx2.Response(
            503 if membership == "outage" else 200,
            json={"value": group_ids},
            request=httpx2.Request("POST", "https://graph.microsoft.com/v1.0/me/checkMemberGroups"),
        )
        with (
            patch("auth_server.routes.oauth_flow.exchange_code_for_token", new_callable=AsyncMock) as exchange,
            patch("auth_server.providers.entra.httpx2.AsyncClient") as http_client,
            patch("auth_server.routes.oauth_flow.get_user_info", new_callable=AsyncMock) as fallback,
        ):
            exchange.return_value = {"access_token": "provider-token", "id_token": "id-token"}
            http_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
            callback = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state},
            )
        fallback.assert_not_awaited()
        device = device_codes_storage[data["device_code"]]
        if membership == "configured":
            assert callback.status_code == 200
            assert device["status"] == "approved"
            assert device["resolved_scope"] == ["servers-read"]
            assert device["mapped_user"]["groups"] == ["jarvis-registry-admin"]
        else:
            assert device["status"] == "scope_denied"
            assert not device.get("resolved_scope")

    def test_device_callback_exception_is_terminal(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        _configure_oauth2(test_client)
        test_client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider()
        _configure_identity_service(test_client)
        data = _start_device_flow(test_client, scope="servers-read")
        verify_response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )
        session_cookie = verify_response.cookies.get(TEMP_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        state_param = _extract_state_from_temp_session(session_cookie)
        with patch(
            "auth_server.routes.oauth_flow.exchange_code_for_token",
            new_callable=AsyncMock,
            side_effect=RuntimeError("provider unavailable"),
        ):
            callback_response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state_param},
                follow_redirects=False,
            )

        token_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert callback_response.status_code == 500
        assert callback_response.text == render_device_server_error_page()
        assert device_codes_storage[data["device_code"]]["status"] == "failed"
        assert device_codes_storage[data["device_code"]]["error_description"] == "Unexpected error during sign-in"
        assert token_response.status_code == 500
        assert token_response.json()["error"] == "server_error"
        assert token_response.json()["error_description"] == "Unexpected error during sign-in"

    def test_device_callback_exception_preserves_terminal_status(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        _configure_oauth2(test_client)
        test_client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider()
        _configure_identity_service(test_client)
        data = _start_device_flow(test_client, scope="servers-read")
        verify_response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )
        session_cookie = verify_response.cookies.get(TEMP_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        device_codes_storage[data["device_code"]]["status"] = "denied"
        state_param = _extract_state_from_temp_session(session_cookie)
        with patch(
            "auth_server.routes.oauth_flow.exchange_code_for_token",
            new_callable=AsyncMock,
            side_effect=RuntimeError("provider unavailable"),
        ):
            callback_response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state_param},
                follow_redirects=False,
            )

        token_response = test_client.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "device_code": data["device_code"],
                "client_id": "jarvis-registry-cli",
            },
        )

        assert callback_response.status_code == 500
        assert device_codes_storage[data["device_code"]]["status"] == "denied"
        assert "error_description" not in device_codes_storage[data["device_code"]]
        assert token_response.status_code == 400
        assert token_response.json()["error"] == "access_denied"

    async def test_device_callback_with_prior_consent_marks_device_approved(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        _configure_oauth2(test_client)
        user_info = {
            "username": "test-user",
            "email": "test@example.com",
            "name": "Test User",
            "id": "idp-123",
            "groups": ["registry-users"],
        }
        test_client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
        _configure_identity_service(test_client)
        grant_id = await test_consent_store.grant_client_consent("user-123", "jarvis-registry-cli")
        data = _start_device_flow(test_client, scope="servers-read")
        verify_response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )
        session_cookie = verify_response.cookies.get(TEMP_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        state_param = _extract_state_from_temp_session(session_cookie)
        with (
            patch("auth_server.routes.oauth_flow.exchange_code_for_token", new_callable=AsyncMock) as exchange_token,
            patch("auth_server.routes.oauth_flow.map_groups_to_scopes", return_value=["servers-read", "agents-read"]),
        ):
            exchange_token.return_value = {"access_token": "provider-token"}
            response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state_param},
            )

        assert response.status_code == 200
        exchange_token.assert_awaited_once()
        assert exchange_token.await_args.args[3] == "http://localhost:8888/auth/oauth2/callback/entra"
        assert "Your device is connected" in response.text
        assert device_codes_storage[data["device_code"]]["status"] == "approved"
        assert device_codes_storage[data["device_code"]]["resolved_scope"] == ["servers-read"]
        assert device_codes_storage[data["device_code"]]["consent_grant_id"] == grant_id

    def test_device_callback_without_prior_consent_redirects_to_consent(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        _configure_oauth2(test_client)
        user_info = {
            "username": "test-user",
            "email": "test@example.com",
            "name": "Test User",
            "id": "idp-123",
            "groups": ["registry-users"],
        }
        test_client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
        _configure_identity_service(test_client)
        test_consent_store.default_client_consent = False
        data = _start_device_flow(test_client, scope="servers-read")
        verify_response = test_client.post(
            f"{API_PREFIX}/oauth2/device/verify",
            data={"user_code": data["user_code"]},
            follow_redirects=False,
        )
        session_cookie = verify_response.cookies.get(TEMP_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        state_param = _extract_state_from_temp_session(session_cookie)
        with (
            patch("auth_server.routes.oauth_flow.exchange_code_for_token", new_callable=AsyncMock) as exchange_token,
            patch("auth_server.routes.oauth_flow.map_groups_to_scopes", return_value=["servers-read", "agents-read"]),
        ):
            exchange_token.return_value = {"access_token": "provider-token"}
            response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state_param},
                follow_redirects=False,
            )

        assert response.status_code == 302
        exchange_token.assert_awaited_once()
        assert exchange_token.await_args.args[3] == "http://localhost:8888/auth/oauth2/callback/entra"
        assert "/oauth2/consent?nonce=" in response.headers["location"]
        assert device_codes_storage[data["device_code"]]["status"] == "pending"
        assert len(test_pending_consent_store.pending) == 1

    async def test_approve_device_consent_marks_device_approved(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)
        nonce = "device-consent-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": data["device_code"],
                "mapped_user": {
                    "username": "test-user",
                    "email": "test@example.com",
                    "name": "Test User",
                    "idp_id": "idp-123",
                    "groups": [],
                    "user_id": "user-123",
                },
                "resolved_scopes": ["skills-read"],
                "session_data": {"client_id": "jarvis-registry-cli"},
            },
        )

        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)
        response = test_client.post(
            f"{API_PREFIX}/oauth2/consent/approve",
            data={"nonce": nonce},
            follow_redirects=False,
        )

        assert response.status_code == 200
        assert _cookies_from_response(response)[CONSENT_NONCE_COOKIE_NAME]["max-age"] == "0"
        assert "Your device is connected" in response.text
        assert device_codes_storage[data["device_code"]]["status"] == "approved"
        assert ("user-123", "jarvis-registry-cli") in test_consent_store.client_consents
        assert device_codes_storage[data["device_code"]][
            "consent_grant_id"
        ] == await test_consent_store.get_client_grant_id("user-123", "jarvis-registry-cli")

    @pytest.mark.usefixtures("clear_device_storage")
    async def test_approve_device_consent_when_code_expires_during_update(self, test_client: TestClient) -> None:
        device_code = _start_device_flow(test_client)["device_code"]
        nonce = "expiring-device-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": device_code,
                "mapped_user": {"user_id": "user-123"},
                "resolved_scopes": ["skills-read"],
                "session_data": {"client_id": "jarvis-registry-cli"},
            },
        )
        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)

        # The read returns the device record, but the key expires before the approval is written.
        with patch.object(
            test_oauth_state_store, "get_device_code", side_effect=test_oauth_state_store.consume_device_code
        ):
            response = test_client.post(f"{API_PREFIX}/oauth2/consent/approve", data={"nonce": nonce})

        assert response.status_code == 400
        assert "This code is invalid or has expired" in response.text
        assert device_code not in device_codes_storage

    async def test_deny_device_consent_marks_device_denied(self, test_client: TestClient, clear_device_storage):
        data = _start_device_flow(test_client)
        nonce = "device-deny-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": data["device_code"],
                "mapped_user": {"user_id": "user-123"},
                "resolved_scopes": ["skills-read"],
                "session_data": {"client_id": "jarvis-registry-cli"},
            },
        )

        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)
        response = test_client.post(
            f"{API_PREFIX}/oauth2/consent/deny",
            data={"nonce": nonce},
            follow_redirects=False,
        )

        assert response.status_code == 200
        assert _cookies_from_response(response)[CONSENT_NONCE_COOKIE_NAME]["max-age"] == "0"
        assert "You denied this request" in response.text
        assert device_codes_storage[data["device_code"]]["status"] == "denied"

    async def test_consent_page_shows_cli_name(self, test_client: TestClient, clear_device_storage):
        """CLI consent page shows 'Jarvis Registry CLI' via static metadata."""
        nonce = "cli-consent-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": "dummy-device-code",
                "mapped_user": {"user_id": "user-123"},
                "resolved_scopes": ["skills-read"],
                "session_data": {"client_id": "jarvis-registry-cli"},
            },
        )

        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)
        response = test_client.get(f"{API_PREFIX}/oauth2/consent", params={"nonce": nonce})

        assert response.status_code == 200
        assert "Jarvis Registry CLI" in response.text
        assert "Unknown application" not in response.text
        assert "<code>skills-read</code>" in response.text
        assert "View skills, their content and files, and their security scan results." in response.text

    async def test_consent_page_shows_only_mcp_client_ceiling_scope(
        self,
        test_client: TestClient,
        clear_device_storage,
    ):
        nonce = "mcp-consent-nonce"
        await test_pending_consent_store.save(
            nonce,
            {
                "flow_type": "device",
                "device_code": "dummy-device-code",
                "mapped_user": {"user_id": "user-123"},
                "resolved_scopes": ["servers-read", "mcp-proxy-ops"],
                "session_data": {"client_id": "mcp-client-test"},
            },
        )

        test_client.cookies.set(CONSENT_NONCE_COOKIE_NAME, nonce)
        response = test_client.get(f"{API_PREFIX}/oauth2/consent", params={"nonce": nonce})

        assert response.status_code == 200
        assert "<code>mcp-proxy-ops</code>" in response.text
        assert "Act on your behalf to connect to and call tools on your registered MCP servers." in response.text
        assert "servers-read" not in response.text


class TestOAuth2ProvidersListing:
    def test_returns_every_enabled_provider(self, test_client: TestClient):
        config = {
            "providers": {
                "entra": {"enabled": True, "display_name": "Microsoft Entra ID"},
                "google": {"enabled": True, "display_name": "Google"},
            }
        }
        test_client.app.dependency_overrides[get_oauth2_config] = lambda: config

        response = test_client.get(f"{API_PREFIX}/oauth2/providers")

        assert response.status_code == 200
        names = {p["name"] for p in response.json()["providers"]}
        assert names == {"entra", "google"}

    def test_omits_disabled_google(self, test_client: TestClient):
        config = {
            "providers": {
                "entra": {"enabled": True, "display_name": "Microsoft Entra ID"},
                "google": {"enabled": False, "display_name": "Google"},
            }
        }
        test_client.app.dependency_overrides[get_oauth2_config] = lambda: config

        response = test_client.get(f"{API_PREFIX}/oauth2/providers")

        names = {p["name"] for p in response.json()["providers"]}
        assert names == {"entra"}


def _extract_state_from_temp_session(session_cookie: str) -> str:
    signer = URLSafeTimedSerializer("test-secret-key-for-testing")
    session_data = signer.loads(session_cookie)
    assert session_data["flow_type"] == "device"
    return session_data["state"]


class TestCallbackIdentityResolution:
    """Identity resolution happens once, after access checks and before consent."""

    def _callback(
        self,
        client: TestClient,
        flow: str,
        *,
        groups: list[str] | None = None,
        requested_scope: str | None = None,
        identity_error: Exception | None = None,
    ) -> tuple[httpx2.Response, Mock, str | None]:
        _configure_oauth2(client)
        provider = _mock_entra_provider({"groups": ["jarvis-registry-admin"] if groups is None else groups})
        client.app.dependency_overrides[get_auth_provider] = lambda: provider
        identity_service = _configure_identity_service(client, user_id="new-user-id")
        identity_service.resolve_or_provision.side_effect = identity_error
        device_code = None
        if flow == "device":
            data = _start_device_flow(client, scope=requested_scope)
            device_code = data["device_code"]
            response = client.post(
                f"{API_PREFIX}/oauth2/device/verify",
                data={"user_code": data["user_code"]},
                follow_redirects=False,
            )
            cookie = response.cookies[TEMP_SESSION_COOKIE_NAME]
            state = _extract_state_from_temp_session(cookie)
        else:
            state = "identity-callback-state"
            session = {
                "state": state,
                "provider": "entra",
                "client_id": "mcp-client-test",
                "client_redirect_uri": "http://localhost/callback",
                "code_challenge": "test-challenge",
                "code_challenge_method": "S256",
                "requested_scope": requested_scope,
            }
            cookie = URLSafeTimedSerializer(settings.secret_key).dumps(session)
            client.cookies.set(TEMP_SESSION_COOKIE_NAME, cookie)
        with patch(
            "auth_server.routes.oauth_flow.exchange_code_for_token",
            new_callable=AsyncMock,
            return_value={"access_token": "provider-token", "id_token": "provider-id-token"},
        ):
            response = client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "provider-code", "state": state},
                follow_redirects=False,
            )
        return response, identity_service, device_code

    @pytest.mark.parametrize("flow", ["browser", "device"])
    @pytest.mark.parametrize("requested_scope", [None, "servers-read"])
    def test_zero_scopes_never_provisions(
        self, test_client: TestClient, flow: str, requested_scope: str | None
    ) -> None:
        response, service, device_code = self._callback(test_client, flow, groups=[], requested_scope=requested_scope)
        service.resolve_or_provision.assert_not_awaited()
        assert not authorization_codes_storage
        if flow == "device":
            assert response.status_code == 400
            assert device_codes_storage[device_code]["status"] == "scope_denied"
            assert not test_pending_consent_store.pending
        else:
            assert response.status_code == 302
            location = urlsplit(response.headers["location"])
            if requested_scope:
                assert location.path == f"{API_PREFIX}/oauth2/redirect-error-consent"
                nonce = parse_qs(location.query)["nonce"][0]
                assert len(test_pending_consent_store.pending) == 1
                pending = test_pending_consent_store.pending[nonce]
                assert pending["flow_type"] == "redirect_error"
                assert pending["error"] == "invalid_scope"
            else:
                assert "error" in parse_qs(location.query)
                assert not test_pending_consent_store.pending

    def test_scope_failure_stays_on_registry_when_consent_store_fails(self, test_client: TestClient) -> None:
        with patch.object(test_pending_consent_store, "save", side_effect=RedisError("unavailable")) as save:
            response, service, _ = self._callback(test_client, "browser", groups=[], requested_scope="servers-read")

        save.assert_awaited_once()
        assert save.await_args.args[1]["flow_type"] == "redirect_error"
        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location._replace(query="").geturl() == settings.registry_error_redirect
        assert set(parse_qs(location.query)) == {"error"}
        cookies = _cookies_from_response(response)
        assert cookies[TEMP_SESSION_COOKIE_NAME]["max-age"] == "0"
        assert CONSENT_NONCE_COOKIE_NAME not in cookies
        service.resolve_or_provision.assert_not_awaited()
        assert not authorization_codes_storage
        assert not test_pending_consent_store.pending

    @pytest.mark.parametrize("flow", ["browser", "device"])
    def test_new_user_requires_third_party_consent(self, test_client: TestClient, flow: str) -> None:
        test_consent_store.default_client_consent = False
        response, service, device_code = self._callback(test_client, flow)
        service.resolve_or_provision.assert_awaited_once()
        identity = service.resolve_or_provision.await_args.args[0]
        assert identity.provider == "entra"
        assert identity.issuer == "https://login.microsoftonline.com/tenant/v2.0"
        assert identity.subject == "provider-subject-123"
        assert identity.object_id == "provider-object-123"
        assert identity.email_trusted is True
        assert response.status_code == 302
        assert "/oauth2/consent?nonce=" in response.headers["location"]
        nonce = parse_qs(urlsplit(response.headers["location"]).query)["nonce"][0]
        cookies = _cookies_from_response(response)
        assert cookies[TEMP_SESSION_COOKIE_NAME]["max-age"] == "0"
        assert cookies[CONSENT_NONCE_COOKIE_NAME].value == nonce
        ttl = settings.device_code_expiry_seconds if device_code else PENDING_CONSENT_TTL_SECONDS
        assert cookies[CONSENT_NONCE_COOKIE_NAME]["max-age"] == str(ttl)
        pending = test_pending_consent_store.pending[nonce]
        assert pending["mapped_user"]["user_id"] == "new-user-id"
        assert pending["mapped_user"]["subject"] == identity.subject
        assert not authorization_codes_storage
        if device_code:
            assert device_codes_storage[device_code]["status"] == "pending"

    @pytest.mark.parametrize("flow", ["browser", "device"])
    @pytest.mark.parametrize("error_kind", ["conflict", "untrusted"])
    def test_identity_failure_stops_login(self, test_client: TestClient, flow: str, error_kind: str) -> None:
        from urllib.parse import parse_qs, urlparse

        from auth_server.routes.oauth_flow import IDENTITY_CONFLICT_MESSAGE, UNTRUSTED_EMAIL_MESSAGE
        from registry_pkgs.oauth.identity import IdentityConflictError, UntrustedEmailError

        error = (
            IdentityConflictError("provider_mismatch", "existing-user")
            if error_kind == "conflict"
            else UntrustedEmailError()
        )
        expected = IDENTITY_CONFLICT_MESSAGE if error_kind == "conflict" else UNTRUSTED_EMAIL_MESSAGE
        response, service, device_code = self._callback(test_client, flow, identity_error=error)
        service.resolve_or_provision.assert_awaited_once()
        assert not authorization_codes_storage
        assert not test_pending_consent_store.pending
        assert _cookies_from_response(response)[TEMP_SESSION_COOKIE_NAME]["max-age"] == "0"
        if flow == "device":
            assert response.status_code == 400
            device = device_codes_storage[device_code]
            assert device["status"] == "failed"
            assert device["error_description"] == expected
            assert html.escape(expected, quote=False) in response.text
            assert "try again" not in response.text
        else:
            assert response.status_code == 302
            assert parse_qs(urlparse(response.headers["location"]).query)["error"] == [expected]

    @pytest.mark.parametrize("flow", ["browser", "device"])
    @pytest.mark.parametrize("error_kind", ["database", "validation"])
    def test_unexpected_identity_error_does_not_log_sensitive_data(
        self, test_client: TestClient, flow: str, error_kind: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        from pydantic import ValidationError
        from pymongo.errors import DuplicateKeyError

        sensitive = "pii@example.com secret"
        error = (
            DuplicateKeyError(sensitive)
            if error_kind == "database"
            else ValidationError.from_exception_data(
                "User", [{"type": "string_type", "loc": ("email",), "input": {"sensitive": sensitive}}]
            )
        )
        assert sensitive in str(error)
        response, service, device_code = self._callback(test_client, flow, identity_error=error)
        service.resolve_or_provision.assert_awaited_once()
        assert sensitive not in caplog.text
        assert f"provider=entra error_type={type(error).__name__}" in caplog.text
        assert "in oauth2_callback" in caplog.text
        assert "resolve_or_provision(identity)" in caplog.text
        assert not authorization_codes_storage
        assert not test_pending_consent_store.pending
        if flow == "device":
            assert response.status_code == 500
            assert device_codes_storage[device_code]["status"] == "failed"
            assert device_codes_storage[device_code]["error_description"] == "Unexpected error during sign-in"
        else:
            assert response.status_code == 302
            assert "Something+went+wrong+during+sign-in" in response.headers["location"]

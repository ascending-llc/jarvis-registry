"""
Integration tests for OAuth 2.0 Access Token Scoping and Refresh Token Rotation.

Tests:
- Access token scoping during authorization code flow
- Refresh token rotation (OAuth 2.1 best practice)
"""

import json
import logging
import secrets
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer

from auth_server.core.config import settings
from auth_server.core.cookies import TEMP_SESSION_COOKIE_NAME
from auth_server.deps import (
    get_auth_provider,
    get_group_service,
    get_identity_service,
    get_oauth2_config,
    get_oauth_state_store,
    get_signer,
    get_token_grant_service,
)
from auth_server.routes.consent_templates import render_device_scope_error_page
from auth_server.server import app
from auth_server.services.token_grant_service import TokenGrantService
from registry_pkgs.core import client_categories
from registry_pkgs.core.client_categories import CLAUDE_DESKTOP_CLIENT_ID, REGISTRY_CLI_CLIENT_ID, ClientCategory
from registry_pkgs.core.jwt_utils import decode_jwt_unverified
from registry_pkgs.core.oauth_state_store import REFRESH_TOKEN_TTL_SECONDS as REFRESH_TOKEN_EXPIRY_SECONDS
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserNoLongerAuthorizedError,
)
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
    test_oauth_state_store,
)

# API prefix for OAuth endpoints (set in conftest.py via AUTH_SERVER_API_PREFIX env var)
API_PREFIX = "/auth"

# PKCE constants for testing
TEST_CODE_VERIFIER = "test-verifier-1234567890123456789012345678901234567890"  # At least 43 chars
TEST_CODE_CHALLENGE = create_s256_code_challenge(TEST_CODE_VERIFIER)
DESKTOP_REDIRECT_URI = "http://127.0.0.1:47280/callback"


@pytest.fixture
def mock_identity_service():
    """Mock identity_service for user_id resolution."""
    mock_service = MagicMock()
    mock_service.resolve_or_provision = AsyncMock(return_value=SimpleNamespace(id="user-id-123"))
    return mock_service


@pytest.fixture
def test_client_with_identity_service(mock_identity_service):
    """Use in-memory grant stores and a stubbed callback identity resolver."""
    app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
    app.dependency_overrides[get_identity_service] = lambda: mock_identity_service
    app.dependency_overrides[get_group_service] = make_stub_group_service
    app.dependency_overrides[get_token_grant_service] = lambda: TokenGrantService(
        test_oauth_state_store, test_consent_store, make_stub_authorization_resolver()
    )
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.oauth_flow
class TestAccessTokenScoping:
    """Integration tests for access token scope negotiation in authorization code flow."""

    def _create_mock_callback_state(self, client_id: str, redirect_uri: str, requested_scope: str | None = None):
        """Helper to create authorization code with proper session data."""
        authorization_code = secrets.token_urlsafe(32)
        current_time = int(time.time())

        # Mock user info with groups that map to scopes
        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "name": "Test User",
            "idp_id": "test-idp-id",
            "groups": ["jarvis-registry-admin"],  # Maps to all scopes in scopes.yml
        }

        authorization_codes_storage[authorization_code] = {
            "token_data": {"access_token": "mock-idp-token", "id_token": "mock-id-token"},
            "user_info": user_info,
            "client_id": client_id,
            "expires_at": current_time + 600,
            "used": False,
            "code_challenge": TEST_CODE_CHALLENGE,
            "code_challenge_method": "S256",
            "redirect_uri": redirect_uri,
            "resource": None,
            "created_at": current_time,
            "resolved_scope": None,  # Will be computed based on requested_scope
        }

        return authorization_code, user_info

    @pytest.mark.parametrize(
        ("client_secret", "as_json"),
        [
            (None, False),
            ("", False),
            ("wrong-secret", False),
            ("sëcret", False),
            pytest.param("\ud800", True, id="json-unpaired-surrogate"),
        ],
    )
    def test_registry_code_exchange_rejects_invalid_secret(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
        client_secret: str | None,
        as_json: bool,
    ) -> None:
        auth_code, _ = self._create_mock_callback_state(settings.registry_app_name, settings.registry_redirect_uri)
        data = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": settings.registry_redirect_uri,
            "client_id": settings.registry_app_name,
            "code_verifier": TEST_CODE_VERIFIER,
        }
        if client_secret is not None:
            data["client_secret"] = client_secret

        url = f"{API_PREFIX}/oauth2/token"
        if as_json:
            # Escape the surrogate so the JSON decoder, not the HTTP client, handles it.
            response = test_client_with_identity_service.post(
                url, content=json.dumps(data, ensure_ascii=True), headers={"Content-Type": "application/json"}
            )
        else:
            response = test_client_with_identity_service.post(url, data=data)

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client"
        assert auth_code in authorization_codes_storage

    def test_desktop_public_code_exchange_caps_scope(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
    ) -> None:
        auth_code, _ = self._create_mock_callback_state(CLAUDE_DESKTOP_CLIENT_ID, DESKTOP_REDIRECT_URI)
        authorization_codes_storage[auth_code]["resolved_scope"] = [
            "mcp-proxy-ops",
            "servers-read",
            "a2a-proxy-ops",
        ]

        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": DESKTOP_REDIRECT_URI,
                "client_id": CLAUDE_DESKTOP_CLIENT_ID,
                "code_verifier": TEST_CODE_VERIFIER,
            },
        )

        assert response.status_code == 200
        token_data = response.json()
        jwt_payload = decode_jwt_unverified(token_data["access_token"])
        assert jwt_payload["client_id"] == CLAUDE_DESKTOP_CLIENT_ID
        assert jwt_payload["scope"] == token_data["scope"] == "mcp-proxy-ops"
        assert token_data["refresh_token"]
        refresh_data = refresh_tokens_storage[token_data["refresh_token"]]
        assert refresh_data["client_id"] == CLAUDE_DESKTOP_CLIENT_ID
        assert refresh_data["scope"] == "mcp-proxy-ops"
        assert auth_code not in authorization_codes_storage

    @pytest.mark.parametrize(
        ("redirect_uri", "code_verifier", "challenge_method", "expected_error", "expected_reason"),
        [
            (
                "http://127.0.0.1:51234/callback",
                TEST_CODE_VERIFIER,
                "S256",
                "invalid_grant",
                "redirect_uri mismatch",
            ),
            (DESKTOP_REDIRECT_URI, None, "S256", "invalid_request", "code_verifier required"),
            (
                DESKTOP_REDIRECT_URI,
                TEST_CODE_VERIFIER,
                "plain",
                "invalid_request",
                "code_challenge_method must be S256",
            ),
            (
                DESKTOP_REDIRECT_URI,
                "wrong-verifier-1234567890123456789012345678901234567890",
                "S256",
                "invalid_grant",
                "code_verifier validation failed",
            ),
        ],
        ids=["redirect-mismatch", "missing-verifier", "non-s256", "wrong-verifier"],
    )
    def test_desktop_code_exchange_rejections_log_reason_without_credentials(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
        caplog: pytest.LogCaptureFixture,
        redirect_uri: str,
        code_verifier: str | None,
        challenge_method: str,
        expected_error: str,
        expected_reason: str,
    ) -> None:
        auth_code, _ = self._create_mock_callback_state(CLAUDE_DESKTOP_CLIENT_ID, DESKTOP_REDIRECT_URI)
        authorization_codes_storage[auth_code]["code_challenge_method"] = challenge_method
        sensitive_secret = "sensitive-client-secret-for-log-test"
        request_data = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "client_id": CLAUDE_DESKTOP_CLIENT_ID,
            "client_secret": sensitive_secret,
        }
        if code_verifier is not None:
            request_data["code_verifier"] = code_verifier

        with caplog.at_level(logging.WARNING, logger="auth_server.services.token_grant_service"):
            response = test_client_with_identity_service.post(f"{API_PREFIX}/oauth2/token", data=request_data)

        assert response.status_code == 400
        assert response.json()["error"] == expected_error
        assert expected_reason in response.json()["error_description"]
        assert any(
            record.name == "auth_server.services.token_grant_service"
            and record.levelno == logging.WARNING
            and CLAUDE_DESKTOP_CLIENT_ID in record.getMessage()
            and expected_reason in record.getMessage()
            for record in caplog.records
        )
        sensitive_values = [auth_code, TEST_CODE_VERIFIER, sensitive_secret, "mock-idp-token", "mock-id-token"]
        if code_verifier is not None:
            sensitive_values.append(code_verifier)
        assert all(value not in caplog.text for value in sensitive_values)
        assert auth_code in authorization_codes_storage
        assert not refresh_tokens_storage

    @pytest.mark.parametrize(
        ("code_client_id", "store_code", "expected_error", "expected_reason"),
        [
            (CLAUDE_DESKTOP_CLIENT_ID, False, "invalid_grant", "authorization code not found or expired"),
            ("mcp-client-other", True, "invalid_client", "client_id mismatch"),
        ],
        ids=["unknown-code", "client-id-mismatch"],
    )
    def test_desktop_code_lookup_rejections_log_reason_without_code(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
        caplog: pytest.LogCaptureFixture,
        code_client_id: str,
        store_code: bool,
        expected_error: str,
        expected_reason: str,
    ) -> None:
        auth_code, _ = self._create_mock_callback_state(code_client_id, DESKTOP_REDIRECT_URI)
        if not store_code:
            del authorization_codes_storage[auth_code]

        with caplog.at_level(logging.WARNING, logger="auth_server.services.token_grant_service"):
            response = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": DESKTOP_REDIRECT_URI,
                    "client_id": CLAUDE_DESKTOP_CLIENT_ID,
                    "code_verifier": TEST_CODE_VERIFIER,
                },
            )

        assert response.status_code == 400
        assert response.json()["error"] == expected_error
        assert any(
            record.name == "auth_server.services.token_grant_service"
            and record.levelno == logging.WARNING
            and CLAUDE_DESKTOP_CLIENT_ID in record.getMessage()
            and expected_reason in record.getMessage()
            for record in caplog.records
        )
        assert auth_code not in caplog.text
        assert TEST_CODE_VERIFIER not in caplog.text
        assert (auth_code in authorization_codes_storage) is store_code
        assert not refresh_tokens_storage

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    def test_no_scope_requested_uses_default_user_scopes(
        self, mock_map_groups, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that when no scope is requested, user receives their default scopes."""
        # Setup mocks
        default_scopes = ["mcp-proxy-ops"]
        mock_map_groups.return_value = default_scopes

        # Create authorization code without resolved_scope (backward compatibility)
        client_id = "mcp-client-user-gen"
        redirect_uri = "https://example.com/callback"
        auth_code, user_info = self._create_mock_callback_state(client_id, redirect_uri, requested_scope=None)

        # Token request
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": TEST_CODE_VERIFIER,
            },
        )

        assert response.status_code == 200
        token_data = response.json()

        # Decode JWT to verify scope
        access_token = token_data["access_token"]
        jwt_payload = decode_jwt_unverified(access_token)

        # Should contain all default user scopes
        assert jwt_payload["scope"] == " ".join(default_scopes)

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    def test_requested_scope_subset_of_user_scopes(
        self, mock_map_groups, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that when client requests a subset of user scopes, intersection is returned."""
        # Setup mocks
        default_scopes = ["mcp-proxy-ops", "servers-read"]
        mock_map_groups.return_value = default_scopes

        # Simulate callback flow with requested scope
        client_id = "mcp-client-user-gen"
        redirect_uri = "https://example.com/callback"
        requested_scopes = ["mcp-proxy-ops"]  # Subset allowed by the MCP client ceiling

        # Create authorization code with resolved_scope (negotiated in callback)
        auth_code, user_info = self._create_mock_callback_state(client_id, redirect_uri)
        authorization_codes_storage[auth_code]["resolved_scope"] = requested_scopes

        # Token request
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": TEST_CODE_VERIFIER,
            },
        )

        assert response.status_code == 200
        token_data = response.json()

        # Decode JWT to verify scope
        access_token = token_data["access_token"]
        jwt_payload = decode_jwt_unverified(access_token)

        expected_scope = " ".join(requested_scopes)
        refresh_token_data = refresh_tokens_storage[token_data["refresh_token"]]

        # JWT, response, and persisted refresh scope must describe the same grant.
        assert jwt_payload["scope"] == expected_scope
        assert token_data["scope"] == expected_scope
        assert refresh_token_data["scope"] == expected_scope
        assert "servers-read" not in jwt_payload["scope"]

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    @patch("auth_server.routes.oauth_flow.exchange_code_for_token")
    def test_scope_negotiation_in_callback_success(
        self,
        mock_exchange,
        mock_map_groups,
        clear_device_storage,
        mock_identity_service,
    ):
        """Test scope negotiation by calling actual /oauth2/callback route with proper mocks."""

        # Setup: user has these default scopes
        default_scopes = ["servers-read", "agents-read", "servers-write"]
        mock_map_groups.return_value = default_scopes

        # Client requests only a subset
        requested_scopes_str = "servers-read agents-read"

        # Mock OAuth provider token exchange
        mock_exchange.return_value = {
            "access_token": "provider_access_token",
            "id_token": "provider_id_token",
        }

        # Identity returned by the provider's get_user_info
        user_info = {
            "username": "testuser",
            "email": "test@example.com",
            "name": "Test User",
            "id": "user123",
            "groups": ["jarvis-registry-admin"],
        }

        oauth2_config = {
            "providers": {
                "entra": {
                    "enabled": True,
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "token_url": "http://entra/token",
                    "user_info_url": "http://entra/userinfo",
                    "username_claim": "preferred_username",
                    "email_claim": "email",
                    "name_claim": "name",
                    "groups_claim": "groups",
                }
            }
        }

        with patch("auth_server.routes.oauth_flow.settings") as mock_settings:
            mock_settings.auth_server_external_url = "http://localhost:8888"
            mock_settings.auth_server_api_prefix = ""
            mock_settings.oauth_session_ttl_seconds = 600
            mock_settings.secret_key = "test-secret-key"

            test_signer = URLSafeTimedSerializer("test-secret-key")

            app.dependency_overrides = {}
            app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
            app.dependency_overrides[get_oauth2_config] = lambda: oauth2_config
            app.dependency_overrides[get_identity_service] = lambda: mock_identity_service
            app.dependency_overrides[get_group_service] = make_stub_group_service
            app.dependency_overrides[get_signer] = lambda: test_signer
            app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)

            test_client = TestClient(app)

            # Create signed session with requested_scope
            session_data = {
                "state": "test_state",
                "client_state": "client_state_123",
                "provider": "entra",
                "redirect_uri": "https://example.com/callback",
                "client_id": "test-client",
                "client_redirect_uri": "https://example.com/callback",
                "code_challenge": TEST_CODE_CHALLENGE,
                "code_challenge_method": "S256",
                "requested_scope": requested_scopes_str,
            }
            oauth2_temp_session = test_signer.dumps(session_data)

            # Call the actual callback route
            test_client.cookies.set(TEMP_SESSION_COOKIE_NAME, oauth2_temp_session)
            response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "auth_code_123", "state": "test_state"},
                follow_redirects=False,
            )

            # Should redirect with authorization code
            assert response.status_code == 302
            redirect_url = response.headers["location"]
            assert redirect_url.startswith("https://example.com/callback?code=")
            assert "state=client_state_123" in redirect_url

            # Extract authorization code from redirect
            query_params = parse_qs(urlsplit(redirect_url).query)
            auth_code = query_params["code"][0]
            assert query_params["state"][0] == "client_state_123"

            # Verify resolved_scope is stored correctly in authorization_codes_storage
            assert auth_code in authorization_codes_storage
            auth_code_data = authorization_codes_storage[auth_code]
            resolved_scope = auth_code_data["resolved_scope"]

            # Should be intersection: requested ∩ default
            assert resolved_scope == ["servers-read", "agents-read"]
            assert "servers-write" not in resolved_scope

            # Cleanup
            app.dependency_overrides = {}

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    @patch("auth_server.routes.oauth_flow.exchange_code_for_token")
    @pytest.mark.parametrize(
        ("client_id", "redirect_uri"),
        [
            ("mcp-client-test", "https://example.com/callback"),
            (CLAUDE_DESKTOP_CLIENT_ID, DESKTOP_REDIRECT_URI),
            (settings.registry_app_name, settings.registry_redirect_uri),
        ],
        ids=["dcr", "static", "registry"],
    )
    def test_scope_negotiation_empty_intersection_returns_error(
        self,
        mock_exchange: AsyncMock,
        mock_map_groups: MagicMock,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
        mock_identity_service: MagicMock,
        client_id: str,
        redirect_uri: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Only Registry can receive invalid_scope without a redirect confirmation."""
        mock_map_groups.return_value = ["servers-read", "agents-read"]
        mock_exchange.return_value = {"access_token": "provider_access_token"}
        client = test_client_with_identity_service
        client.base_url = "https://testserver"
        signer = URLSafeTimedSerializer(settings.secret_key)
        app.dependency_overrides[get_signer] = lambda: signer
        app.dependency_overrides[get_oauth2_config] = lambda: {"providers": {"entra": {"enabled": True}}}
        app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider({"groups": ["basic-user"]})
        session_data = {
            "state": "test_state",
            "client_state": "client_state_456",
            "provider": "entra",
            "client_id": client_id,
            "client_redirect_uri": redirect_uri,
            "code_challenge": TEST_CODE_CHALLENGE,
            "code_challenge_method": "S256",
            "requested_scope": "admin-access system-ops",
        }
        client.cookies.set(TEMP_SESSION_COOKIE_NAME, signer.dumps(session_data))

        response = client.get(
            f"{API_PREFIX}/oauth2/callback/entra",
            params={"code": "auth_code_456", "state": "test_state"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        mock_identity_service.resolve_or_provision.assert_not_awaited()
        assert not authorization_codes_storage
        assert (
            f"client_id={client_id!r} requested=['admin-access', 'system-ops'] available=['servers-read', 'agents-read']"
        ) in caplog.text

        description = "Requested scopes are not available for this user"
        if client_id != settings.registry_app_name:
            location = urlsplit(response.headers["location"])
            consent_url = f"{settings.auth_server_external_url}/oauth2/redirect-error-consent"
            assert location._replace(query="").geturl() == consent_url
            nonce = parse_qs(location.query)["nonce"][0]
            assert test_pending_consent_store.pending == {
                nonce: {
                    "flow_type": "redirect_error",
                    "redirect_uri": redirect_uri,
                    "error": "invalid_scope",
                    "error_description": description,
                    "client_state": "client_state_456",
                }
            }
            page = client.get(f"{location.path}?{location.query}", follow_redirects=False)
            assert page.status_code == 200
            assert "invalid_scope" in page.text
            assert redirect_uri in page.text
            assert f'action="{location.path}/approve"' in page.text
            assert f'action="{location.path}/deny"' in page.text

            response = client.post(f"{location.path}/approve", data={"nonce": nonce}, follow_redirects=False)
            assert response.status_code == 302

        destination = urlsplit(response.headers["location"])
        assert destination._replace(query="").geturl() == redirect_uri
        assert parse_qs(destination.query) == {
            "error": ["invalid_scope"],
            "error_description": [description],
            "state": ["client_state_456"],
        }
        assert not test_pending_consent_store.pending
        assert not authorization_codes_storage

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    @patch("auth_server.routes.oauth_flow.exchange_code_for_token")
    async def test_device_scope_negotiation_failure_is_terminal(
        self,
        mock_exchange,
        mock_map_groups,
        clear_device_storage,
        mock_identity_service,
        caplog: pytest.LogCaptureFixture,
    ):
        """Device scope rejection renders a distinct page and immediately stops token polling."""

        requested_scopes = "skills-proxy-ops"
        device_code = "scope-denied-device-code"
        await test_oauth_state_store.save_device_code(
            device_code,
            {
                "client_id": "jarvis-registry-cli",
                "scope": requested_scopes,
                "status": "pending",
                "expires_at": int(time.time()) + 600,
            },
            600,
        )
        mock_map_groups.return_value = ["servers-read", "agents-read"]
        mock_exchange.return_value = {
            "access_token": "provider_access_token",
            "id_token": "provider_id_token",
        }
        user_info = {
            "username": "basicuser",
            "email": None,
            "name": None,
            "id": "user456",
            "groups": ["basic-user"],
        }
        oauth2_config = {
            "providers": {
                "entra": {
                    "enabled": True,
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "token_url": "http://entra/token",
                    "user_info_url": "http://entra/userinfo",
                }
            }
        }

        with patch("auth_server.routes.oauth_flow.settings") as mock_settings:
            mock_settings.auth_server_external_url = "http://localhost:8888"
            mock_settings.auth_server_api_prefix = ""
            mock_settings.oauth_session_ttl_seconds = 600

            signer = URLSafeTimedSerializer("test-secret-key")
            app.dependency_overrides = {}
            app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
            app.dependency_overrides[get_oauth2_config] = lambda: oauth2_config
            app.dependency_overrides[get_identity_service] = lambda: mock_identity_service
            app.dependency_overrides[get_group_service] = make_stub_group_service
            app.dependency_overrides[get_signer] = lambda: signer
            app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
            app.dependency_overrides[get_token_grant_service] = lambda: TokenGrantService(
                test_oauth_state_store, test_consent_store, make_stub_authorization_resolver()
            )

            test_client = TestClient(app)
            session = signer.dumps(
                {
                    "state": "device-state",
                    "provider": "entra",
                    "flow_type": "device",
                    "device_code": device_code,
                }
            )
            test_client.cookies.set(TEMP_SESSION_COOKIE_NAME, session)

            callback_response = test_client.get(
                f"{API_PREFIX}/oauth2/callback/entra",
                params={"code": "auth-code", "state": "device-state"},
            )
            token_response = test_client.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_code,
                    "client_id": "jarvis-registry-cli",
                },
            )

        assert callback_response.status_code == 400
        assert callback_response.text == render_device_scope_error_page()
        assert "client_id='jarvis-registry-cli' requested=['skills-proxy-ops']" in caplog.text
        assert device_codes_storage[device_code]["status"] == "scope_denied"
        assert token_response.status_code == 400
        assert token_response.json()["error"] == "invalid_scope"
        assert token_response.json()["error_description"] == "Requested scopes are not available for this user"
        app.dependency_overrides = {}

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    def test_backward_compatibility_without_resolved_scope(
        self, mock_map_groups, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that old authorization codes without resolved_scope still work."""
        # Setup mocks
        default_scopes = ["mcp-proxy-ops"]
        mock_map_groups.return_value = default_scopes

        # Create authorization code WITHOUT resolved_scope field (old format)
        client_id = "mcp-client-user-gen"
        redirect_uri = "https://example.com/callback"
        auth_code, user_info = self._create_mock_callback_state(client_id, redirect_uri)

        # Remove resolved_scope to simulate old code
        del authorization_codes_storage[auth_code]["resolved_scope"]

        # Token request should still work
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": TEST_CODE_VERIFIER,
            },
        )

        assert response.status_code == 200
        token_data = response.json()

        # Should fall back to computing from groups
        access_token = token_data["access_token"]
        jwt_payload = decode_jwt_unverified(access_token)
        assert jwt_payload["scope"] == " ".join(default_scopes)


@pytest.mark.integration
@pytest.mark.oauth_flow
class TestRefreshTokenRotation:
    """Integration tests for refresh token rotation (OAuth 2.1)."""

    def test_refresh_token_rotation_generates_new_token(
        self, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that using a refresh token generates a new refresh token."""

        # Setup initial refresh token
        client_id = "mcp-client-user-gen"
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }

        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        # Use refresh token to get new access token
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": client_id,
            },
        )

        assert response.status_code == 200
        token_data = response.json()

        # Verify new access token
        assert "access_token" in token_data
        assert token_data["token_type"] == "Bearer"

        # Verify new refresh token is different
        new_refresh_token = token_data["refresh_token"]
        assert new_refresh_token is not None
        assert new_refresh_token != old_refresh_token

        # Verify old refresh token is deleted
        assert old_refresh_token not in refresh_tokens_storage

        # Verify new refresh token exists and has extended expiry
        assert new_refresh_token in refresh_tokens_storage
        new_token_data = refresh_tokens_storage[new_refresh_token]
        assert new_token_data["client_id"] == client_id
        assert new_token_data["user_info"] == user_info
        assert new_token_data["scope"] == "mcp-proxy-ops"

        # Verify expiry is extended
        assert new_token_data["expires_at"] > current_time + 1209500  # Close to 14 days

    def test_refresh_token_is_not_rotated_when_access_token_minting_fails(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage,
    ):
        client_id = "mcp-client-user-gen"
        old_refresh_token = secrets.token_urlsafe(32)
        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": {"user_id": "user-id-123", "username": "test_user", "groups": ["jarvis-registry-admin"]},
            "scope": "mcp-proxy-ops",
            "expires_at": int(time.time()) + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        with patch(
            "auth_server.services.token_grant_service.mint_managed_agent_token_with_scope",
            side_effect=RuntimeError("signer unavailable"),
        ):
            response = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": old_refresh_token,
                    "client_id": client_id,
                },
            )

        assert response.status_code == 500
        assert old_refresh_token in refresh_tokens_storage
        assert list(refresh_tokens_storage) == [old_refresh_token]

    @pytest.mark.parametrize("client_id", ["mcp-client-user-gen", CLAUDE_DESKTOP_CLIENT_ID])
    def test_refresh_token_requires_client_consent(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage,
        mock_identity_service,
        client_id: str,
    ):
        """Existing refresh tokens must not mint new access tokens until the user consents."""
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())
        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }
        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        test_consent_store.default_client_consent = False
        try:
            response = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": old_refresh_token,
                    "client_id": client_id,
                },
            )
        finally:
            test_consent_store.default_client_consent = True

        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "invalid_grant"
        assert "consent" in body["error_description"].lower()
        assert old_refresh_token in refresh_tokens_storage
        assert len(refresh_tokens_storage) == 1
        mock_identity_service.resolve_or_provision.assert_not_awaited()

    @pytest.mark.parametrize("client_id", ["mcp-client-user-gen", CLAUDE_DESKTOP_CLIENT_ID])
    async def test_refresh_token_with_client_consent_rotates(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage,
        client_id: str,
    ):
        """A prior consent record allows refresh-token rotation to continue."""
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())
        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }
        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }
        test_consent_store.default_client_consent = False
        grant_id = await test_consent_store.grant_client_consent("user-id-123", client_id)
        refresh_tokens_storage[old_refresh_token]["consent_grant_id"] = grant_id
        try:
            response = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": old_refresh_token,
                    "client_id": client_id,
                },
            )
        finally:
            test_consent_store.default_client_consent = True

        assert response.status_code == 200
        new_refresh_token = response.json()["refresh_token"]
        assert old_refresh_token not in refresh_tokens_storage
        assert new_refresh_token in refresh_tokens_storage
        assert refresh_tokens_storage[new_refresh_token]["consent_grant_id"] == grant_id

    @pytest.mark.parametrize("client_id", ["mcp-client-user-gen", CLAUDE_DESKTOP_CLIENT_ID])
    async def test_old_refresh_token_cannot_be_reused(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage: None,
        monkeypatch: pytest.MonkeyPatch,
        client_id: str,
    ) -> None:
        """Test that after rotation, old refresh token is invalidated."""

        # Setup initial refresh token
        monkeypatch.setattr(test_consent_store, "default_client_consent", False)
        grant_id = await test_consent_store.grant_client_consent("user-id-123", client_id)
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }

        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "consent_grant_id": grant_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        # First use: should succeed
        response1 = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": client_id,
            },
        )

        assert response1.status_code == 200

        # Second use: should fail (token rotated)
        response2 = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": client_id,
            },
        )

        assert response2.status_code == 400
        error_data = response2.json()
        assert error_data["error"] == "invalid_grant"

    def test_refresh_token_rotation_chain(self, test_client_with_identity_service: TestClient, clear_device_storage):
        """Test that refresh tokens can be rotated multiple times in a chain."""

        client_id = "mcp-client-user-gen"
        current_time = int(time.time())

        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }

        # Start with initial refresh token
        rt1 = secrets.token_urlsafe(32)
        refresh_tokens_storage[rt1] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        # First rotation
        response1 = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id},
        )
        assert response1.status_code == 200
        rt2 = response1.json()["refresh_token"]
        assert rt2 != rt1
        assert rt1 not in refresh_tokens_storage
        assert rt2 in refresh_tokens_storage

        # Second rotation
        response2 = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={"grant_type": "refresh_token", "refresh_token": rt2, "client_id": client_id},
        )
        assert response2.status_code == 200
        rt3 = response2.json()["refresh_token"]
        assert rt3 != rt2
        assert rt2 not in refresh_tokens_storage
        assert rt3 in refresh_tokens_storage

        # Third rotation
        response3 = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={"grant_type": "refresh_token", "refresh_token": rt3, "client_id": client_id},
        )
        assert response3.status_code == 200
        rt4 = response3.json()["refresh_token"]
        assert rt4 != rt3
        assert rt3 not in refresh_tokens_storage
        assert rt4 in refresh_tokens_storage

    def test_refresh_token_scope_preserved(self, test_client_with_identity_service: TestClient, clear_device_storage):
        """Test that scope is preserved when rotating refresh tokens."""

        client_id = "mcp-client-user-gen"
        original_scope = "mcp-proxy-ops"
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }

        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": original_scope,
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        # Use refresh token
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": client_id,
            },
        )

        assert response.status_code == 200
        token_data = response.json()

        # Verify scope preserved in response
        assert token_data["scope"] == original_scope

        # Verify scope preserved in new refresh token
        new_refresh_token = token_data["refresh_token"]
        new_token_data = refresh_tokens_storage[new_refresh_token]
        assert new_token_data["scope"] == original_scope

        # Verify scope in access token JWT
        access_token = token_data["access_token"]
        jwt_payload = decode_jwt_unverified(access_token)
        assert jwt_payload["scope"] == original_scope

    def test_refresh_token_scope_is_narrowed_by_current_ceiling(
        self,
        test_client_with_identity_service: TestClient,
        clear_device_storage,
    ):
        """A tightened client ceiling applies immediately and remains narrowed across rotations."""
        client_id = "mcp-client-user-gen"
        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "groups": ["jarvis-registry-admin"],
        }
        current_refresh_token = secrets.token_urlsafe(32)
        refresh_tokens_storage[current_refresh_token] = {
            "client_id": client_id,
            "user_info": user_info,
            "scope": "mcp-proxy-ops",
            "expires_at": int(time.time()) + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        first_response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={"grant_type": "refresh_token", "refresh_token": current_refresh_token, "client_id": client_id},
        )
        assert first_response.status_code == 200
        assert first_response.json()["scope"] == "mcp-proxy-ops"
        current_refresh_token = first_response.json()["refresh_token"]

        original_policy = client_categories.get_client_policy(ClientCategory.MCP_DCR)
        assert original_policy is not None
        tightened_policy = client_categories.ClientPolicy(
            category=ClientCategory.MCP_DCR,
            allowed_grant_types=original_policy.allowed_grant_types,
            max_scopes=frozenset(),
            client_id_prefix=original_policy.client_id_prefix,
            default_scope=original_policy.default_scope,
        )
        with patch.dict(client_categories._CLIENT_POLICIES, {ClientCategory.MCP_DCR: tightened_policy}):
            response = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": current_refresh_token,
                    "client_id": client_id,
                },
            )
            assert response.status_code == 200
            token_data = response.json()
            current_refresh_token = token_data["refresh_token"]
            assert decode_jwt_unverified(token_data["access_token"])["scope"] == ""
            assert token_data["scope"] == ""
            assert refresh_tokens_storage[current_refresh_token]["scope"] == ""

            # Subsequent refresh with no remaining scope is rejected with invalid_grant.
            follow_up = test_client_with_identity_service.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": current_refresh_token,
                    "client_id": client_id,
                },
            )
            assert follow_up.status_code == 400
            assert follow_up.json()["error"] == "invalid_grant"

    def test_refresh_token_invalid_token(self, test_client_with_identity_service: TestClient, clear_device_storage):
        """Test that using an invalid refresh token returns error."""
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": "invalid-token",
                "client_id": "test-client",
            },
        )

        assert response.status_code == 400
        error_data = response.json()
        assert error_data["error"] == "invalid_grant"

    def test_refresh_token_expired(self, test_client_with_identity_service: TestClient, clear_device_storage):
        """Test that expired refresh token is rejected and removed."""

        client_id = "mcp-client-user-gen"
        expired_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        # Create expired refresh token
        refresh_tokens_storage[expired_refresh_token] = {
            "client_id": client_id,
            "user_info": {"user_id": "user-id-123", "username": "test_user", "email": "test@example.com", "groups": []},
            "scope": "mcp-proxy-ops",
            "expires_at": current_time - 1,  # Expired
        }

        # Try to use expired token
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": expired_refresh_token,
                "client_id": client_id,
            },
        )

        assert response.status_code == 400
        error_data = response.json()
        assert error_data["error"] == "invalid_grant"

        # Verify expired token was removed
        assert expired_refresh_token not in refresh_tokens_storage

    def test_refresh_token_client_id_mismatch(
        self, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that refresh token with mismatched client_id is rejected."""
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        # Create refresh token for client-1
        refresh_tokens_storage[old_refresh_token] = {
            "client_id": "client-1",
            "user_info": {"user_id": "user-id-123", "username": "test_user", "email": "test@example.com", "groups": []},
            "scope": "servers-read",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        # Try to use with client-2
        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": "client-2",
            },
        )

        assert response.status_code == 400
        error_data = response.json()
        assert error_data["error"] == "invalid_client"

        # Verify token not removed (not expired, just wrong client)
        assert old_refresh_token in refresh_tokens_storage

    async def test_refresh_token_invalid_client_secret(
        self, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test client_secret_post clients must provide the registered secret for refresh_token grant."""
        client_id = "secret-client"
        old_refresh_token = secrets.token_urlsafe(32)
        current_time = int(time.time())

        await test_oauth_state_store.save_client(
            client_id,
            {
                "client_id": client_id,
                "client_secret": "correct-secret",
                "token_endpoint_auth_method": "client_secret_post",
            },
        )
        refresh_tokens_storage[old_refresh_token] = {
            "client_id": client_id,
            "user_info": {"user_id": "user-id-123", "username": "test_user", "email": "test@example.com", "groups": []},
            "scope": "servers-read",
            "expires_at": current_time + REFRESH_TOKEN_EXPIRY_SECONDS,
        }

        response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh_token,
                "client_id": client_id,
                "client_secret": "wrong-secret",
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client"
        assert old_refresh_token in refresh_tokens_storage


@pytest.mark.integration
@pytest.mark.oauth_flow
class TestScopingAndRotationIntegration:
    """Integration tests combining scoping and rotation."""

    @patch("auth_server.routes.oauth_flow.map_groups_to_scopes")
    def test_scoped_token_refresh_preserves_scope(
        self, mock_map_groups, test_client_with_identity_service: TestClient, clear_device_storage
    ):
        """Test that refreshing a scoped access token preserves the negotiated scope."""
        default_scopes = ["mcp-proxy-ops", "servers-read"]
        mock_map_groups.return_value = default_scopes

        # Simulate authorization code flow with scoped token
        client_id = "mcp-client-user-gen"
        redirect_uri = "https://example.com/callback"
        negotiated_scopes = ["mcp-proxy-ops"]  # Subset allowed by the MCP client ceiling

        # Create authorization code with resolved scope
        auth_code = secrets.token_urlsafe(32)
        current_time = int(time.time())

        user_info = {
            "user_id": "user-id-123",
            "username": "test_user",
            "email": "test@example.com",
            "name": "Test User",
            "idp_id": "test-idp-id",
            "groups": ["jarvis-registry-admin"],
        }

        authorization_codes_storage[auth_code] = {
            "token_data": {"access_token": "mock-idp-token"},
            "user_info": user_info,
            "client_id": client_id,
            "expires_at": current_time + 600,
            "used": False,
            "code_challenge": TEST_CODE_CHALLENGE,
            "code_challenge_method": "S256",
            "redirect_uri": redirect_uri,
            "resource": None,
            "created_at": current_time,
            "resolved_scope": negotiated_scopes,  # Scoped token
        }

        # Exchange auth code for tokens
        token_response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": TEST_CODE_VERIFIER,
            },
        )

        assert token_response.status_code == 200
        token_data = token_response.json()

        # Verify initial access token has negotiated scope
        access_token_1 = token_data["access_token"]
        jwt_payload_1 = decode_jwt_unverified(access_token_1)
        assert jwt_payload_1["scope"] == " ".join(negotiated_scopes)

        # Get refresh token
        refresh_token_1 = token_data["refresh_token"]
        assert refresh_token_1 is not None

        # Use refresh token to get new access token
        refresh_response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token_1,
                "client_id": client_id,
            },
        )

        assert refresh_response.status_code == 200
        refresh_data = refresh_response.json()

        # Verify refreshed access token still has negotiated scope (not full scope)
        access_token_2 = refresh_data["access_token"]
        jwt_payload_2 = decode_jwt_unverified(access_token_2)
        assert jwt_payload_2["scope"] == " ".join(negotiated_scopes)
        assert "servers-read" not in jwt_payload_2["scope"]

        # Verify new refresh token was issued
        refresh_token_2 = refresh_data["refresh_token"]
        assert refresh_token_2 != refresh_token_1

        # Verify old refresh token cannot be reused
        reuse_response = test_client_with_identity_service.post(
            f"{API_PREFIX}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token_1,
                "client_id": client_id,
            },
        )
        assert reuse_response.status_code == 400

    async def test_refresh_recomputes_scopes_rejects_deleted_user_and_recovers_from_503(
        self, clear_device_storage, mock_identity_service
    ):
        """End-to-end refresh flow with a stub resolver: dropped scope, 503 without rotation, invalid_grant."""
        client_id = REGISTRY_CLI_CLIENT_ID
        await test_oauth_state_store.save_client(
            client_id,
            {
                "client_id": client_id,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "redirect_uris": [DESKTOP_REDIRECT_URI],
                "token_endpoint_auth_method": "none",
            },
        )

        resolver = make_stub_authorization_resolver(
            scope_groups=["jarvis-registry-read-only"],
            scopes=["skills-read"],
        )
        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_identity_service] = lambda: mock_identity_service
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_token_grant_service] = lambda: TokenGrantService(
            test_oauth_state_store, test_consent_store, resolver
        )
        try:
            client = TestClient(app)
            refresh_token_1 = secrets.token_urlsafe(32)
            await test_oauth_state_store.save_refresh_token(
                refresh_token_1,
                {
                    "client_id": client_id,
                    "user_info": {
                        "user_id": "user-id-123",
                        "username": "alice@example.com",
                        "email": "alice@example.com",
                        "groups": ["jarvis-registry-admin"],
                    },
                    "scope": "mcp-proxy-ops skills-read",
                    "issued_at": int(time.time()),
                    "expires_at": int(time.time()) + REFRESH_TOKEN_EXPIRY_SECONDS,
                },
            )

            # 1. Transient IdP failure -> 503 without rotating the refresh token
            resolver.resolve.side_effect = AuthorizationLookupUnavailableError("idp down")
            resp_503 = client.post(
                f"{API_PREFIX}/oauth2/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token_1, "client_id": client_id},
            )
            assert resp_503.status_code == 503
            assert resp_503.json()["error"] == "temporarily_unavailable"

            # 2. Recovery with demoted role -> same refresh token succeeds with narrowed scope
            resolver.resolve.side_effect = None
            resolver.resolve.return_value = CurrentAuthorization(
                user=SimpleNamespace(id="user-id-123"),
                scope_groups=["jarvis-registry-read-only"],
                scopes=["skills-read"],
            )
            resp_ok = client.post(
                f"{API_PREFIX}/oauth2/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token_1, "client_id": client_id},
            )
            assert resp_ok.status_code == 200
            data_ok = resp_ok.json()
            assert data_ok["scope"] == "skills-read"
            claims = decode_jwt_unverified(data_ok["access_token"])
            assert claims["groups"] == ["jarvis-registry-read-only"]

            # 3. Deleted user -> 400 invalid_grant
            resolver.resolve.side_effect = UserNoLongerAuthorizedError("user deleted")
            resp_400 = client.post(
                f"{API_PREFIX}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": data_ok["refresh_token"],
                    "client_id": client_id,
                },
            )
            assert resp_400.status_code == 400
            assert resp_400.json()["error"] == "invalid_grant"
        finally:
            app.dependency_overrides.clear()

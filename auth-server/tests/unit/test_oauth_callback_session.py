"""
Unit tests for OAuth callback session handling.

Tests state binding and session expiration scenarios.
"""

import base64
import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from auth_server.core.config import settings
from auth_server.deps import get_group_service, get_oauth2_config, get_oauth_state_store, get_signer
from auth_server.server import app
from tests.conftest import make_stub_group_service
from tests.support.oauth_state_store import test_oauth_state_store


@pytest.fixture
def mock_oauth_config():
    """Mock OAuth2 configuration"""
    return {
        "providers": {
            "entra": {
                "enabled": True,
                "client_id": "test-client-id",
                "client_secret": "test-secret",
                "auth_url": "https://login.test.com/authorize",
                "token_url": "https://login.test.com/token",
                "userinfo_url": "https://login.test.com/userinfo",
                "response_type": "code",
                "grant_type": "authorization_code",
                "scopes": ["openid", "profile", "email"],
                "username_claim": "preferred_username",
                "email_claim": "email",
                "name_claim": "name",
                "groups_claim": "groups",
                "display_name": "Microsoft Entra ID",
            }
        }
    }


@pytest.fixture
def mock_signer():
    return URLSafeTimedSerializer("test-secret-key")


class TestLoginState:
    @pytest.mark.parametrize("resource", [None, "https://example.com/gateway/proxy/mcpgw/mcp"])
    def test_provider_nonce_is_bound_to_signed_session(
        self,
        test_client: TestClient,
        mock_oauth_config: dict,
        mock_signer: URLSafeTimedSerializer,
        resource: str | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(app.dependency_overrides, get_oauth2_config, lambda: mock_oauth_config)
        monkeypatch.setitem(app.dependency_overrides, get_signer, lambda: mock_signer)
        params = {
            "client_id": "mcp-client-test",
            "response_type": "code",
            "redirect_uri": "http://localhost/callback",
            "code_challenge": "test123",
            "code_challenge_method": "S256",
            "state": "client-state",
        }
        if resource:
            params["resource"] = resource

        response = test_client.get("/auth/oauth2/login/entra", params=params, follow_redirects=False)

        assert response.status_code == 302
        nonce = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
        session = mock_signer.loads(response.cookies[settings.oauth2_temp_session_cookie_name])
        assert session["state"] == nonce
        assert session["client_state"] == params["state"]
        assert nonce != params["state"]
        assert session.get("resource") == resource
        assert ("resource" in session) == (resource is not None)


class TestSessionExpiration:
    """Test session expiration handling with 401 responses"""

    def test_signature_expired_returns_401_with_www_authenticate(self, test_client, mock_oauth_config):
        """Test that SignatureExpired returns 401 with WWW-Authenticate header"""
        # Create a state with resource
        resource_url = "https://jarvis-demo.ascendingdc.com/gateway/proxy/mcpgw"
        state_data = {"nonce": "test-nonce", "resource": resource_url}
        state = base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode().rstrip("=")

        mock_signer = MagicMock(spec=URLSafeTimedSerializer)
        mock_signer.loads.side_effect = SignatureExpired("Session expired")

        app.dependency_overrides = {}

        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_oauth2_config] = lambda: mock_oauth_config
        app.dependency_overrides[get_signer] = lambda: mock_signer

        test_client.cookies.set(settings.oauth2_temp_session_cookie_name, "expired_session")
        response = test_client.get(
            "/auth/oauth2/callback/entra",
            params={"code": "fake_code", "state": state},
        )

        # Should return 401
        assert response.status_code == 401

        # Should have WWW-Authenticate header with resource_metadata
        assert "www-authenticate" in response.headers
        www_auth = response.headers["www-authenticate"]

        assert 'Bearer realm="jarvis-resources"' in www_auth

        # Check response body
        assert "OAuth session expired" in response.json()["detail"]

    def test_bad_signature_returns_401_with_www_authenticate(self, test_client, mock_oauth_config):
        """Test that BadSignature returns 401 (not 400) with WWW-Authenticate header"""
        # Create a state with resource
        resource_url = "https://jarvis-demo.ascendingdc.com/gateway/proxy/mcpgw"
        state_data = {"nonce": "test-nonce", "resource": resource_url}
        state = base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode().rstrip("=")

        mock_signer = MagicMock(spec=URLSafeTimedSerializer)
        mock_signer.loads.side_effect = BadSignature("Invalid signature")

        app.dependency_overrides = {}

        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_oauth2_config] = lambda: mock_oauth_config
        app.dependency_overrides[get_signer] = lambda: mock_signer

        test_client.cookies.set(settings.oauth2_temp_session_cookie_name, "invalid_session")
        response = test_client.get(
            "/auth/oauth2/callback/entra",
            params={"code": "fake_code", "state": state},
        )

        # Should return 401 (not 400)
        assert response.status_code == 401

        # Should have WWW-Authenticate header with resource_metadata
        assert "www-authenticate" in response.headers
        www_auth = response.headers["www-authenticate"]

        assert 'Bearer realm="jarvis-resources"' in www_auth
        assert "resource_metadata" not in www_auth

        # Check response body (both SignatureExpired and BadSignature use same message)
        assert "OAuth session expired" in response.json()["detail"]


class TestMissingParameters:
    """Test handling of missing required parameters"""

    def test_missing_code_parameter(self, test_client, mock_oauth_config, mock_signer):
        """Test that missing code parameter returns 400"""

        app.dependency_overrides = {}

        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_oauth2_config] = lambda: mock_oauth_config
        app.dependency_overrides[get_signer] = lambda: mock_signer

        test_client.cookies.set(settings.oauth2_temp_session_cookie_name, "test_session")
        response = test_client.get(
            "/auth/oauth2/callback/entra",
            params={"state": "test_state"},
        )

        assert response.status_code == 400
        assert "Missing required OAuth2 parameters" in response.json()["detail"]

    def test_missing_state_parameter(self, test_client, mock_oauth_config, mock_signer):
        """Test that missing state parameter returns 400"""

        app.dependency_overrides = {}

        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_oauth2_config] = lambda: mock_oauth_config
        app.dependency_overrides[get_signer] = lambda: mock_signer

        test_client.cookies.set(settings.oauth2_temp_session_cookie_name, "test_session")
        response = test_client.get(
            "/auth/oauth2/callback/entra",
            params={"code": "test_code"},
        )

        assert response.status_code == 400
        assert "Missing required OAuth2 parameters" in response.json()["detail"]

    def test_missing_session_cookie(self, test_client, mock_oauth_config, mock_signer):
        """Test that missing session cookie returns 400"""
        app.dependency_overrides = {}

        app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
        app.dependency_overrides[get_group_service] = make_stub_group_service
        app.dependency_overrides[get_oauth2_config] = lambda: mock_oauth_config
        app.dependency_overrides[get_signer] = lambda: mock_signer

        response = test_client.get("/auth/oauth2/callback/entra", params={"code": "test_code", "state": "test_state"})

        assert response.status_code == 400
        assert "Missing required OAuth2 parameters" in response.json()["detail"]

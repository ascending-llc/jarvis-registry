"""
Pytest configuration and shared fixtures for auth_server tests.
"""

import os
import secrets
from collections.abc import AsyncIterator, Generator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from registry_pkgs.directory import CurrentAuthorization, GroupService, UserAuthorizationResolver
from registry_pkgs.testing.fixtures import (
    disable_dotenv_loading,
    setup_test_entra_sync_credentials,
    setup_test_rsa_keys,
    setup_test_scope_group_ids,
)

# Set environment variables BEFORE importing the app
# This ensures settings are loaded with correct values
disable_dotenv_loading()
setup_test_scope_group_ids()
setup_test_entra_sync_credentials()
os.environ["AUTH_SERVER_EXTERNAL_URL"] = "http://localhost:8888"
os.environ["AUTH_SERVER_API_PREFIX"] = "/auth"
os.environ["AUTH_PROVIDER"] = "entra"
os.environ["SECRET_KEY"] = "test-secret-key-for-testing"
os.environ["REGISTRY_CLIENT_SECRET"] = secrets.token_hex(32)
os.environ["CREDS_KEY"] = "00" * 16

_test_rsa_key = setup_test_rsa_keys()


pytest_plugins = ["registry_pkgs.testing.pytest_output"]


class _InMemoryConsentStore:
    def __init__(self) -> None:
        self.client_consents: dict[tuple[str, str], str] = {}
        self.server_consents: set[tuple[str, str, str]] = set()
        self.default_client_consent = True

    async def get_client_grant_id(self, user_id: str, client_id: str) -> str | None:
        return self.client_consents.get((user_id, client_id), "1" if self.default_client_consent else None)

    async def grant_client_consent(self, user_id: str, client_id: str) -> str:
        return self.client_consents.setdefault((user_id, client_id), secrets.token_urlsafe(16))

    async def has_server_consent(self, user_id: str, client_id: str, server_path: str) -> bool:
        return (user_id, client_id, server_path) in self.server_consents

    async def grant_server_consent(self, user_id: str, client_id: str, server_path: str) -> None:
        self.server_consents.add((user_id, client_id, server_path))


class _InMemoryPendingConsentStore:
    def __init__(self) -> None:
        self.pending: dict[str, dict] = {}

    async def save(self, nonce: str, data: dict, ttl_seconds: int = 600) -> None:
        self.pending[nonce] = dict(data)

    async def peek(self, nonce: str) -> dict | None:
        return self.pending.get(nonce)

    async def consume(self, nonce: str) -> dict | None:
        return self.pending.pop(nonce, None)


test_consent_store = _InMemoryConsentStore()
test_pending_consent_store = _InMemoryPendingConsentStore()


async def _seed_default_oauth_state() -> None:
    from tests.support.oauth_state_store import test_oauth_state_store

    test_oauth_state_store.clear()
    test_consent_store.client_consents.clear()
    test_consent_store.server_consents.clear()
    test_consent_store.default_client_consent = True
    test_pending_consent_store.pending.clear()
    await test_oauth_state_store.save_client(
        "mcp-client-test",
        {
            "client_id": "mcp-client-test",
            "client_secret": "test-secret",
            "client_name": "Default Test Client",
            "redirect_uris": [
                "http://localhost/callback",
                "https://example.com/callback",
                "https://us-east-1.quicksight.aws.amazon.com/sn/oauthcallback",
            ],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp-proxy-ops",
            "token_endpoint_auth_method": "none",
            "registered_at": 0,
            "ip_address": "127.0.0.1",
        },
    )
    await test_oauth_state_store.save_client(
        "mcp-client-user-gen",
        {
            "client_id": "mcp-client-user-gen",
            "client_name": "User-Generated Token Client",
            "redirect_uris": [
                "http://localhost/callback",
                "https://example.com/callback",
            ],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp-proxy-ops",
            "token_endpoint_auth_method": "none",
            "registered_at": 0,
            "ip_address": "127.0.0.1",
        },
    )


@pytest.fixture
def jwt_rsa_key() -> rsa.RSAPrivateKey:
    return _test_rsa_key


@pytest.fixture
def mock_redis_client() -> Mock:
    """Mock Redis client used by auth-server lifespan tests."""
    return Mock(spec=Redis)


@pytest.fixture(autouse=True)
def mock_auth_server_infra(mock_redis_client: Mock) -> Generator[None, None, None]:
    """Mock external infrastructure so tests do not require MongoDB or Redis."""
    with (
        patch("auth_server.server.init_mongodb", new_callable=AsyncMock),
        patch("auth_server.server.close_mongodb", new_callable=AsyncMock),
        patch("auth_server.server.create_async_redis_client", return_value=mock_redis_client),
        patch("auth_server.server.close_async_redis_client"),
    ):
        yield


@pytest.fixture(autouse=True)
def auth_server_test_container() -> Generator[None, None, None]:
    """Provide container-backed consent deps for tests that clear dependency_overrides."""
    from auth_server.server import app

    app.state.container = SimpleNamespace(
        consent_store=test_consent_store,
        pending_consent_store=test_pending_consent_store,
    )
    yield


def make_stub_group_service() -> Mock:
    group_service = Mock(spec=GroupService)
    group_service.sync_user_group_memberships = AsyncMock()
    return group_service


def make_stub_authorization_resolver(
    *,
    scope_groups: list[str] | None = None,
    scopes: list[str] | None = None,
) -> Mock:
    from registry_pkgs.core.scopes import map_groups_to_scopes

    resolved_groups = ["jarvis-registry-admin"] if scope_groups is None else scope_groups
    resolved_scopes = map_groups_to_scopes(resolved_groups) if scopes is None else scopes
    resolver = Mock(spec=UserAuthorizationResolver)
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=SimpleNamespace(id="user-123"),
            scope_groups=resolved_groups,
            scopes=resolved_scopes,
        )
    )
    return resolver


@pytest.fixture
def auth_server_app():
    """Import and return the auth server FastAPI app."""
    from auth_server.deps import (
        get_client_registration_service,
        get_consent_store,
        get_group_service,
        get_oauth_state_store,
        get_pending_consent_store,
        get_token_grant_service,
    )
    from auth_server.server import app
    from auth_server.services.client_registration_service import ClientRegistrationService
    from auth_server.services.token_grant_service import TokenGrantService
    from tests.support.oauth_state_store import test_oauth_state_store

    stub_group_service = make_stub_group_service()
    stub_resolver = make_stub_authorization_resolver()
    if not hasattr(app.state, "container"):
        app.state.container = SimpleNamespace(
            consent_store=test_consent_store,
            pending_consent_store=test_pending_consent_store,
            group_service=stub_group_service,
            authorization_resolver=stub_resolver,
        )
    app.dependency_overrides[get_oauth_state_store] = lambda: test_oauth_state_store
    app.dependency_overrides[get_consent_store] = lambda: test_consent_store
    app.dependency_overrides[get_pending_consent_store] = lambda: test_pending_consent_store
    app.dependency_overrides[get_group_service] = lambda: stub_group_service
    # Token grants consume the identity already stored by the callback.
    app.dependency_overrides[get_client_registration_service] = lambda: ClientRegistrationService(
        test_oauth_state_store
    )
    app.dependency_overrides[get_token_grant_service] = lambda: TokenGrantService(
        test_oauth_state_store, test_consent_store, stub_resolver
    )
    return app


@pytest.fixture
async def test_client(auth_server_app) -> AsyncIterator[TestClient]:
    """Create a test client for the auth server."""
    await _seed_default_oauth_state()
    with TestClient(auth_server_app) as client:
        yield client
    from tests.support.oauth_state_store import test_oauth_state_store

    test_oauth_state_store.clear()
    test_consent_store.client_consents.clear()
    test_consent_store.server_consents.clear()
    test_consent_store.default_client_consent = True
    test_pending_consent_store.pending.clear()


@pytest.fixture
def mock_auth_provider():
    """Mock authentication provider for testing."""
    mock_provider = Mock()
    mock_provider.get_jwks.return_value = {
        "keys": [{"kty": "RSA", "use": "sig", "kid": "test-key-id", "n": "test-modulus", "e": "AQAB"}]
    }

    with patch("auth_server.providers.factory.get_auth_provider", return_value=mock_provider):
        yield mock_provider


@pytest.fixture
async def clear_device_storage():
    """Clear device flow, client registration, authorization code, and refresh token storage before and after each test."""
    from tests.support.oauth_state_store import test_oauth_state_store

    await _seed_default_oauth_state()

    yield

    test_oauth_state_store.clear()
    test_consent_store.client_consents.clear()
    test_consent_store.server_consents.clear()
    test_consent_store.default_client_consent = True
    test_pending_consent_store.pending.clear()


# Test markers
pytest.mark.auth = pytest.mark.auth
pytest.mark.oauth_device = pytest.mark.oauth_device
pytest.mark.well_known = pytest.mark.well_known
pytest.mark.integration = pytest.mark.integration
pytest.mark.unit = pytest.mark.unit

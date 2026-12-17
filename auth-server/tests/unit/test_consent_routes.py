"""Unit tests for auth-server consent routes."""

import secrets
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from itsdangerous import URLSafeTimedSerializer

from auth_server.core.config import settings
from auth_server.core.cookies import CONSENT_NONCE_COOKIE_NAME, TEMP_SESSION_COOKIE_NAME
from auth_server.deps import (
    get_auth_provider,
    get_consent_store,
    get_group_service,
    get_identity_service,
    get_oauth2_config,
    get_oauth_state_store,
    get_pending_consent_store,
    get_signer,
)
from auth_server.routes.oauth_flow import router
from tests.conftest import make_stub_group_service
from tests.support.auth_provider import _mock_entra_provider
from tests.support.oauth_state_store import InMemoryOAuthStateStore


class _InMemoryConsentStore:
    def __init__(self) -> None:
        self.client_consents: dict[tuple[str, str], str] = {}

    async def get_client_grant_id(self, user_id: str, client_id: str) -> str | None:
        return self.client_consents.get((user_id, client_id))

    async def grant_client_consent(self, user_id: str, client_id: str) -> str:
        return self.client_consents.setdefault((user_id, client_id), secrets.token_urlsafe(16))


class _InMemoryPendingConsentStore:
    def __init__(self) -> None:
        self.pending: dict[str, dict[str, Any]] = {}

    async def save(self, nonce: str, data: dict[str, Any], ttl_seconds: int = 600) -> None:
        self.pending[nonce] = dict(data)

    async def peek(self, nonce: str) -> dict[str, Any] | None:
        return self.pending.get(nonce)

    async def consume(self, nonce: str) -> dict[str, Any] | None:
        return self.pending.pop(nonce, None)


def _assert_nonce_cookie_deleted(response: Response) -> None:
    cookies = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookies.load(header)
    assert cookies[CONSENT_NONCE_COOKIE_NAME]["max-age"] == "0"


def _pending_payload() -> dict[str, Any]:
    return {
        "token_data": {"access_token": "provider-token"},
        "mapped_user": {
            "user_id": "507f1f77bcf86cd799439011",
            "username": "alice",
            "groups": [],
        },
        "session_data": {
            "client_id": "external-client",
            "client_redirect_uri": "https://client.example.com/callback",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "client_state": "client-state",
        },
        "resolved_scopes": ["servers-read"],
    }


def _redirect_error_pending_payload() -> dict[str, Any]:
    return {
        "flow_type": "redirect_error",
        "redirect_uri": "http://localhost:43123/callback?existing=1",
        "error": "invalid_client",
        "error_description": "Unknown client_id",
        "client_state": "client-state",
    }


async def _client() -> tuple[TestClient, InMemoryOAuthStateStore, _InMemoryConsentStore, _InMemoryPendingConsentStore]:
    oauth_store = InMemoryOAuthStateStore()
    await oauth_store.save_client(
        "external-client",
        {
            "client_id": "external-client",
            "client_name": "External App",
            "client_uri": "https://client.example.com",
            "registered_at": 1_700_000_000,
            "ip_address": "127.0.0.1",
        },
    )
    consent_store = _InMemoryConsentStore()
    pending_store = _InMemoryPendingConsentStore()

    app = FastAPI()
    app.include_router(router, prefix="/auth")
    app.dependency_overrides[get_oauth_state_store] = lambda: oauth_store
    app.dependency_overrides[get_consent_store] = lambda: consent_store
    app.dependency_overrides[get_pending_consent_store] = lambda: pending_store
    app.dependency_overrides[get_group_service] = make_stub_group_service
    return TestClient(app), oauth_store, consent_store, pending_store


def _oauth2_config() -> dict[str, Any]:
    return {
        "providers": {
            "entra": {
                "enabled": True,
                "client_id": "provider-client",
                "client_secret": "provider-secret",
                "token_url": "https://idp.example.com/token",
                "user_info_url": "https://idp.example.com/userinfo",
                "grant_type": "authorization_code",
                "response_type": "code",
                "scopes": ["openid", "profile"],
            }
        }
    }


def _identity_service() -> MagicMock:
    service = MagicMock()
    service.resolve_or_provision = AsyncMock(return_value=SimpleNamespace(id="507f1f77bcf86cd799439011"))
    return service


async def test_consent_page_requires_query_and_cookie_nonce_match() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.get(
        "/auth/oauth2/consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert "This link has expired" in response.text


async def test_consent_page_renders_client_metadata_and_post_forms() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.get(
        "/auth/oauth2/consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 200
    assert "External App" in response.text
    assert 'action="/auth/oauth2/consent/approve"' in response.text
    assert 'action="/auth/oauth2/consent/deny"' in response.text
    assert "Redirects to" in response.text
    assert "https://client.example.com/callback" in response.text
    assert '<table class="scopes">' not in response.text


async def test_consent_page_renders_only_ceiling_filtered_scopes() -> None:
    client, oauth_store, _, pending_store = await _client()
    await oauth_store.save_client(
        "mcp-client-test",
        {
            "client_id": "mcp-client-test",
            "client_name": "MCP Test Client",
        },
    )
    payload = _pending_payload()
    payload["session_data"]["client_id"] = "mcp-client-test"
    payload["resolved_scopes"] = ["servers-read", "mcp-proxy-ops"]
    await pending_store.save("nonce-mcp", payload)

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-mcp")
    response = client.get(
        "/auth/oauth2/consent",
        params={"nonce": "nonce-mcp"},
    )

    assert response.status_code == 200
    assert '<table class="scopes">' in response.text
    assert "<code>mcp-proxy-ops</code>" in response.text
    assert "Act on your behalf to connect to and call tools on your registered MCP servers." in response.text
    assert "servers-read" not in response.text


async def test_consent_page_omits_redirect_uri_for_device_flow() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save(
        "nonce-device",
        {
            "flow_type": "device",
            "device_code": "dev-code-1",
            "mapped_user": {
                "user_id": "507f1f77bcf86cd799439011",
                "username": "alice",
                "groups": [],
            },
            "resolved_scopes": ["servers-read"],
            "session_data": {"client_id": "external-client"},
        },
    )

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-device")
    response = client.get(
        "/auth/oauth2/consent",
        params={"nonce": "nonce-device"},
    )

    assert response.status_code == 200
    assert "External App" in response.text
    assert "Redirects to" not in response.text


async def test_approve_consent_rejects_form_cookie_nonce_mismatch() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.post(
        "/auth/oauth2/consent/approve",
        data={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid or expired consent request"
    assert await pending_store.peek("nonce-1") is not None


async def test_approve_consent_grants_and_finishes_oauth_callback() -> None:
    client, oauth_store, consent_store, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/consent/approve",
        data={"nonce": "nonce-1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    _assert_nonce_cookie_deleted(response)
    location = response.headers["location"]
    assert location.startswith("https://client.example.com/callback")
    query = parse_qs(urlparse(location).query)
    assert query["state"] == ["client-state"]
    auth_code = query["code"][0]
    grant_id = await consent_store.get_client_grant_id("507f1f77bcf86cd799439011", "external-client")
    assert grant_id is not None
    assert (await oauth_store.get_authcode(auth_code))["consent_grant_id"] == grant_id
    assert await pending_store.peek("nonce-1") is None


async def test_deny_consent_is_post_and_consumes_pending_nonce() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/consent/deny",
        data={"nonce": "nonce-1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    _assert_nonce_cookie_deleted(response)
    assert "error=access_denied" in response.headers["location"]
    assert await pending_store.peek("nonce-1") is None


async def test_deny_consent_rejects_form_cookie_nonce_mismatch() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.post(
        "/auth/oauth2/consent/deny",
        data={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid or expired consent request"
    assert await pending_store.peek("nonce-1") is not None


async def test_redirect_error_consent_page_requires_query_and_cookie_nonce_match() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.get(
        "/auth/oauth2/redirect-error-consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert "This link has expired" in response.text


async def test_redirect_error_consent_page_rejects_other_consent_payload_type() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.get(
        "/auth/oauth2/redirect-error-consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert "This link has expired" in response.text
    assert await pending_store.peek("nonce-1") == _pending_payload()


async def test_redirect_error_consent_page_renders_error_and_post_forms() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.get(
        "/auth/oauth2/redirect-error-consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 200
    assert "invalid_client" in response.text
    assert "Unknown client_id" in response.text
    assert "http://localhost:43123/callback?existing=1" in response.text
    assert 'action="/auth/oauth2/redirect-error-consent/approve"' in response.text
    assert 'action="/auth/oauth2/redirect-error-consent/deny"' in response.text
    assert '<a href="http://localhost:43123' not in response.text


async def test_approve_redirect_error_consent_redirects_to_client_once() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/redirect-error-consent/approve",
        data={"nonce": "nonce-1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    _assert_nonce_cookie_deleted(response)
    parsed = urlparse(response.headers["location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "http://localhost:43123/callback"
    assert parse_qs(parsed.query) == {
        "existing": ["1"],
        "error": ["invalid_client"],
        "error_description": ["Unknown client_id"],
        "state": ["client-state"],
    }
    assert await pending_store.peek("nonce-1") is None

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    replay = client.post(
        "/auth/oauth2/redirect-error-consent/approve",
        data={"nonce": "nonce-1"},
    )
    assert replay.status_code == 400
    assert "expired" in replay.json()["detail"]


async def test_approve_redirect_error_consent_rejects_cookie_nonce_mismatch_without_consuming() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.post(
        "/auth/oauth2/redirect-error-consent/approve",
        data={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert await pending_store.peek("nonce-1") is not None


async def test_deny_redirect_error_consent_never_redirects_to_client_and_is_one_shot() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/redirect-error-consent/deny",
        data={"nonce": "nonce-1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    _assert_nonce_cookie_deleted(response)
    assert response.headers["location"].startswith(settings.registry_error_redirect)
    assert "localhost:43123" not in response.headers["location"]
    assert await pending_store.peek("nonce-1") is None

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    replay = client.post(
        "/auth/oauth2/redirect-error-consent/deny",
        data={"nonce": "nonce-1"},
    )
    assert replay.status_code == 400
    assert "expired" in replay.json()["detail"]


async def test_deny_redirect_error_consent_rejects_cookie_nonce_mismatch_without_consuming() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "different")
    response = client.post(
        "/auth/oauth2/redirect-error-consent/deny",
        data={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert await pending_store.peek("nonce-1") is not None


@pytest.mark.parametrize(
    "path",
    [
        "/auth/oauth2/redirect-error-consent/approve",
        "/auth/oauth2/redirect-error-consent/deny",
    ],
)
async def test_redirect_error_actions_reject_other_consent_payload_without_consuming(path: str) -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(path, data={"nonce": "nonce-1"})

    assert response.status_code == 400
    assert "expired" in response.json()["detail"]
    assert await pending_store.peek("nonce-1") == _pending_payload()


async def test_consent_page_rejects_redirect_error_payload_without_consuming() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.get(
        "/auth/oauth2/consent",
        params={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert "This link has expired" in response.text
    assert await pending_store.peek("nonce-1") == _redirect_error_pending_payload()


async def test_approve_consent_rejects_redirect_error_payload_without_consuming() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/consent/approve",
        data={"nonce": "nonce-1"},
    )

    assert response.status_code == 400
    assert "expired" in response.json()["detail"]
    assert await pending_store.peek("nonce-1") == _redirect_error_pending_payload()


async def test_deny_consent_rejects_redirect_error_payload_without_consuming() -> None:
    client, _, _, pending_store = await _client()
    await pending_store.save("nonce-1", _redirect_error_pending_payload())

    client.cookies.set(CONSENT_NONCE_COOKIE_NAME, "nonce-1")
    response = client.post(
        "/auth/oauth2/consent/deny",
        data={"nonce": "nonce-1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"].startswith(settings.registry_error_redirect)
    assert await pending_store.peek("nonce-1") == _redirect_error_pending_payload()


@patch("auth_server.routes.oauth_flow.exchange_code_for_token")
async def test_oauth_callback_without_client_consent_redirects_to_consent(
    mock_exchange_code_for_token,
) -> None:
    client, oauth_store, _, pending_store = await _client()
    signer = URLSafeTimedSerializer("test-secret-key")
    mock_exchange_code_for_token.return_value = {"access_token": "provider-token", "id_token": "provider-id-token"}
    user_info = {
        "username": "alice",
        "email": "alice@example.com",
        "name": "Alice",
        "id": "provider-user",
        "groups": ["jarvis-registry-admin"],
    }

    client.app.dependency_overrides[get_oauth2_config] = _oauth2_config
    client.app.dependency_overrides[get_signer] = lambda: signer
    client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
    client.app.dependency_overrides[get_identity_service] = _identity_service

    session_data = {
        "state": "internal-state",
        "client_state": "client-state",
        "provider": "entra",
        "redirect_uri": "https://client.example.com/callback",
        "client_id": "external-client",
        "client_redirect_uri": "https://client.example.com/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    client.cookies.set(TEMP_SESSION_COOKIE_NAME, signer.dumps(session_data))
    response = client.get(
        "/auth/oauth2/callback/entra",
        params={"code": "idp-code", "state": "internal-state"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("http://localhost:8888/auth/oauth2/consent?nonce=")
    nonce = parse_qs(urlparse(location).query)["nonce"][0]
    assert await pending_store.peek(nonce) is not None
    assert oauth_store.authorization_codes_storage == {}


@patch("auth_server.routes.oauth_flow.exchange_code_for_token")
async def test_oauth_callback_with_cached_client_consent_skips_consent(
    mock_exchange_code_for_token,
) -> None:
    client, oauth_store, consent_store, pending_store = await _client()
    signer = URLSafeTimedSerializer("test-secret-key")
    grant_id = await consent_store.grant_client_consent("507f1f77bcf86cd799439011", "external-client")
    mock_exchange_code_for_token.return_value = {"access_token": "provider-token", "id_token": "provider-id-token"}
    user_info = {
        "username": "alice",
        "email": "alice@example.com",
        "name": "Alice",
        "id": "provider-user",
        "groups": ["jarvis-registry-admin"],
    }

    client.app.dependency_overrides[get_oauth2_config] = _oauth2_config
    client.app.dependency_overrides[get_signer] = lambda: signer
    client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
    client.app.dependency_overrides[get_identity_service] = _identity_service

    session_data = {
        "state": "internal-state",
        "client_state": "client-state",
        "provider": "entra",
        "redirect_uri": "https://client.example.com/callback",
        "client_id": "external-client",
        "client_redirect_uri": "https://client.example.com/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    client.cookies.set(TEMP_SESSION_COOKIE_NAME, signer.dumps(session_data))
    response = client.get(
        "/auth/oauth2/callback/entra",
        params={"code": "idp-code", "state": "internal-state"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://client.example.com/callback")
    auth_code = parse_qs(urlparse(location).query)["code"][0]
    assert (await oauth_store.get_authcode(auth_code))["consent_grant_id"] == grant_id
    assert pending_store.pending == {}


@patch("auth_server.routes.oauth_flow.exchange_code_for_token")
async def test_oauth_callback_registry_client_skips_consent(
    mock_exchange_code_for_token,
) -> None:
    client, oauth_store, _, pending_store = await _client()
    signer = URLSafeTimedSerializer("test-secret-key")
    mock_exchange_code_for_token.return_value = {"access_token": "provider-token", "id_token": "provider-id-token"}
    user_info = {
        "username": "alice",
        "email": "alice@example.com",
        "name": "Alice",
        "id": "provider-user",
        "groups": ["jarvis-registry-admin"],
    }

    client.app.dependency_overrides[get_oauth2_config] = _oauth2_config
    client.app.dependency_overrides[get_signer] = lambda: signer
    client.app.dependency_overrides[get_auth_provider] = lambda: _mock_entra_provider(user_info=user_info)
    client.app.dependency_overrides[get_identity_service] = _identity_service

    session_data = {
        "state": "internal-state",
        "client_state": "client-state",
        "provider": "entra",
        "redirect_uri": "https://registry.example.com/callback",
        "client_id": "jarvis-registry-client",
        "client_redirect_uri": "https://registry.example.com/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    client.cookies.set(TEMP_SESSION_COOKIE_NAME, signer.dumps(session_data))
    response = client.get(
        "/auth/oauth2/callback/entra",
        params={"code": "idp-code", "state": "internal-state"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://registry.example.com/callback")
    auth_code = parse_qs(urlparse(location).query)["code"][0]
    assert "consent_grant_id" not in await oauth_store.get_authcode(auth_code)
    assert pending_store.pending == {}

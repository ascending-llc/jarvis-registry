"""Unit tests for OAuth redirect return-path handling."""

import base64
import json
import logging
import time
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from registry.api.redirect_routes import (
    MAX_RETURN_PATH_LENGTH,
    _decode_client_state,
    _prepare_return_path_for_state,
    _sanitize_return_path,
    oauth2_callback,
    oauth2_login_redirect,
    router,
    settings,
)
from registry.deps import get_authorization_resolver
from registry.utils.crypto_utils import (
    generate_refresh_token,
    verify_access_token,
    verify_refresh_token,
)
from registry_pkgs.core.scopes import map_groups_to_scopes
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserNoLongerAuthorizedError,
)
from tests.oauth_callback_support import full_length_callback


def _encode_state(data: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode("utf-8")).decode("utf-8").rstrip("=")


def _cookies_from_response(response: RedirectResponse) -> SimpleCookie:
    cookies = SimpleCookie()
    for key, value in response.raw_headers:
        if key == b"set-cookie":
            cookies.load(value.decode())
    return cookies


@pytest.fixture
def mock_request() -> Mock:
    request = Mock(spec=Request)
    request.base_url = "http://localhost:8000/"
    request.cookies = {}
    request.headers = {}
    request.url = Mock()
    request.url.scheme = "http"
    return request


@pytest.fixture
def mock_settings():
    with patch("registry.api.redirect_routes.settings") as settings:
        settings.auth_server_url = "http://auth.example.com"
        settings.auth_server_external_url = "http://auth.example.com"
        settings.csrf_cookie_name = "csrf"
        settings.entra_group_sync_enabled = False
        settings.jwt_issuer = "test-issuer"
        settings.jwt_public_key = "test-public-key"
        settings.oauth_session_ttl_seconds = 600
        settings.oauth2_code_verifier_cookie_name = "registry_oauth2_code_verifier"
        settings.oauth2_state_nonce_cookie_name = "registry_oauth2_state_nonce"
        settings.refresh_cookie_name = "refresh"
        settings.registry_app_name = "jarvis-registry-client"
        settings.registry_client_secret = "test-secret"
        settings.registry_client_url = "http://localhost:80/gateway"
        settings.registry_redirect_uri = "http://localhost:7860/redirect"
        settings.registry_url = "http://localhost:7860"
        settings.session_cookie_name = "session"
        settings.session_cookie_secure = False
        yield settings


@pytest.fixture
def mock_user() -> Mock:
    user = Mock()
    user.id = "12345"
    user.username = "testuser"
    user.email = "test@example.com"
    user.role = "user"
    return user


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw",
    [
        "/consent/server?nonce=abc",
        "/",
    ],
)
def test_sanitize_return_path_allows_same_origin_paths(raw: str) -> None:
    assert _sanitize_return_path(raw) == raw


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "login",
        "//evil.com/x",
        "/\\evil.com/x",
        "https://evil.com",
        "/x\r\nSet-Cookie: a=b",
        "/\t\\evil.com",
    ],
)
def test_sanitize_return_path_rejects_unsafe_values(raw: object) -> None:
    assert _sanitize_return_path(raw) == ""


@pytest.mark.unit
def test_prepare_return_path_for_state_rejects_oversized_path() -> None:
    assert _prepare_return_path_for_state("/a" * MAX_RETURN_PATH_LENGTH) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (_encode_state({"nonce": "abc", "next": "/server-registry"}), {"nonce": "abc", "next": "/server-registry"}),
        ("", {}),
        ("not base64", {}),
        (_encode_state(["not", "a", "dict"]), {}),
    ],
)
def test_decode_client_state(raw: str, expected: dict[str, object]) -> None:
    assert _decode_client_state(raw) == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oauth2_login_redirect_carries_next_in_state(mock_settings) -> None:
    response = await oauth2_login_redirect("entra", next_path="/consent/server?nonce=abc")

    assert isinstance(response, RedirectResponse)

    location = response.headers["location"]
    state = location.split("state=", 1)[1].split("&", 1)[0]
    decoded = _decode_client_state(state)
    assert decoded["next"] == "/consent/server?nonce=abc"
    assert decoded["nonce"]
    set_cookie_headers = [value.decode() for key, value in response.raw_headers if key == b"set-cookie"]
    assert any(mock_settings.oauth2_state_nonce_cookie_name in header for header in set_cookie_headers)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oauth2_login_redirect_drops_unsafe_next_from_state(mock_settings) -> None:
    response = await oauth2_login_redirect("entra", next_path="https://evil.com")

    location = response.headers["location"]
    state = location.split("state=", 1)[1].split("&", 1)[0]
    decoded = _decode_client_state(state)
    assert decoded["next"] is None


async def _successful_callback(
    *,
    mock_request: Mock,
    mock_user: Mock,
    state: str | None,
    state_nonce: str | None = "state-nonce",
) -> RedirectResponse:
    token_response = Mock()
    token_response.status_code = 200
    token_response.json.return_value = {"access_token": "test-access-token"}

    user_service = Mock()
    user_service.get_user_by_user_id = AsyncMock(return_value=mock_user)

    with (
        patch("registry.api.redirect_routes.httpx2.AsyncClient") as mock_client,
        patch("registry.api.redirect_routes.decrypt_value", return_value="verifier"),
        patch("registry.api.redirect_routes.decode_jwt", return_value={"sub": "someone", "user_id": "12345"}),
        patch("registry.api.redirect_routes.filter_known_groups", return_value=[]),
        patch(
            "registry.api.redirect_routes.generate_token_pair",
            return_value=("mock-access-token", "mock-refresh-token"),
        ),
    ):
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=token_response)
        response = await oauth2_callback(
            mock_request,
            code="test-auth-code",
            state=state,
            registry_oauth2_code_verifier="a-cookie",
            registry_oauth2_state_nonce=state_nonce,
            user_service=user_service,
        )

    return response


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/mcp/github/oauth/callback", "/api/v1/skill-sync-sources/oauth/callback"])
async def test_login_resumes_oauth_callback_without_logging_state(
    path: str, mock_request: Mock, mock_settings: Mock, mock_user: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    target = full_length_callback(path)
    with caplog.at_level(logging.INFO, logger="registry.api.redirect_routes"):
        login = await oauth2_login_redirect("entra", next_path=target)
    location = login.headers["location"]
    state = parse_qs(urlsplit(location).query)["state"][0]
    assert state not in caplog.text
    assert location not in caplog.text
    assert "callback-state" not in caplog.text
    assert "example%2Bcode" not in caplog.text

    nonce = _cookies_from_response(login)[mock_settings.oauth2_state_nonce_cookie_name].value
    response = await _successful_callback(
        mock_request=mock_request, mock_user=mock_user, state=state, state_nonce=nonce
    )
    assert response.headers["location"] == f"{mock_settings.registry_client_url}{target}"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oauth2_callback_redirects_to_safe_next_path(mock_request, mock_settings, mock_user) -> None:
    state = _encode_state({"nonce": "state-nonce", "next": "/consent/server?nonce=abc"})

    response = await _successful_callback(mock_request=mock_request, mock_user=mock_user, state=state)

    assert response.headers["location"] == f"{mock_settings.registry_client_url}/consent/server?nonce=abc"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        _encode_state({"nonce": "state-nonce"}),
        _encode_state({"nonce": "state-nonce", "next": "https://evil.com"}),
    ],
)
async def test_oauth2_callback_falls_back_to_registry_client_url(
    mock_request,
    mock_settings,
    mock_user,
    state: str | None,
) -> None:
    response = await _successful_callback(mock_request=mock_request, mock_user=mock_user, state=state)

    assert response.headers["location"] == mock_settings.registry_client_url


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "state_nonce"),
    [
        (None, "state-nonce"),
        (_encode_state({"nonce": "state-nonce", "next": "/server-registry"}), None),
        (_encode_state({"nonce": "state-nonce", "next": "/server-registry"}), "wrong-nonce"),
    ],
)
async def test_oauth2_callback_rejects_invalid_state_nonce(
    mock_request,
    mock_user,
    state: str | None,
    state_nonce: str | None,
) -> None:
    response = await _successful_callback(
        mock_request=mock_request,
        mock_user=mock_user,
        state=state,
        state_nonce=state_nonce,
    )

    assert response.headers["location"].endswith("/login?error=oauth2_invalid_state")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oauth2_callback_clears_login_cookies_after_valid_state_error(mock_request) -> None:
    state = _encode_state({"nonce": "state-nonce", "next": "/server-registry"})

    response = await oauth2_callback(
        mock_request,
        code="test-auth-code",
        state=state,
        registry_oauth2_state_nonce="state-nonce",
        user_service=Mock(),
    )

    cookies = _cookies_from_response(response)
    assert response.headers["location"].endswith("/login?error=oauth2_missing_code_verifier")
    assert cookies[settings.oauth2_code_verifier_cookie_name]["max-age"] == "0"
    assert cookies[settings.oauth2_state_nonce_cookie_name]["max-age"] == "0"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_kwargs", "expected_error"),
    [
        ({"error": "oauth2_error", "details": "Provider error"}, "OAuth2%20provider%20error"),
        ({}, "oauth2_missing_code"),
    ],
)
async def test_oauth2_callback_clears_login_cookies_on_early_valid_state_errors(
    mock_request,
    callback_kwargs: dict[str, str],
    expected_error: str,
) -> None:
    state = _encode_state({"nonce": "state-nonce", "next": "/server-registry"})

    response = await oauth2_callback(
        mock_request,
        state=state,
        registry_oauth2_state_nonce="state-nonce",
        user_service=Mock(),
        **callback_kwargs,
    )

    cookies = _cookies_from_response(response)
    assert expected_error in response.headers["location"]
    assert cookies[settings.oauth2_code_verifier_cookie_name]["max-age"] == "0"
    assert cookies[settings.oauth2_state_nonce_cookie_name]["max-age"] == "0"


_REFRESH_USER_ID = "000000000000000000000001"


def _make_user(*, role: str = "USER", email: str = "user@example.com") -> Mock:
    user = Mock()
    user.role = role
    user.email = email
    return user


def _build_refresh_client(resolver: Mock, refresh_jwt: str) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authorization_resolver] = lambda: resolver
    return TestClient(app, cookies={settings.refresh_cookie_name: refresh_jwt})


def _mint_refresh_cookie(
    *,
    user_id: str = _REFRESH_USER_ID,
    username: str = "alice",
    auth_method: str = "oauth2",
    provider: str = "entra",
    groups: list[str] | None = None,
    scopes: list[str] | None = None,
    role: str = "user",
    email: str = "old@example.com",
    session_started_at: int | None = None,
) -> str:
    return generate_refresh_token(
        user_id=user_id,
        username=username,
        auth_method=auth_method,
        provider=provider,
        groups=["jarvis-registry-admin"] if groups is None else groups,
        scopes=map_groups_to_scopes(["jarvis-registry-admin"]) if scopes is None else scopes,
        role=role,
        email=email,
        session_started_at=int(time.time()) - 3600 if session_started_at is None else session_started_at,
    )


def _cookies_from_test_response(response) -> SimpleCookie:
    cookies = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookies.load(header)
    return cookies


def _assert_auth_cookies_cleared(response) -> None:
    cookies = _cookies_from_test_response(response)
    for cookie_name in (
        settings.session_cookie_name,
        settings.refresh_cookie_name,
        settings.csrf_cookie_name,
    ):
        assert cookie_name in cookies
        assert cookies[cookie_name].value == ""
        assert cookies[cookie_name]["max-age"] == "0"


@pytest.mark.unit
def test_refresh_demoted_user_drops_removed_admin_scopes() -> None:
    user_scopes = map_groups_to_scopes(["jarvis-registry-user"])
    resolver = Mock()
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=_make_user(role="USER", email="alice@example.com"),
            scope_groups=["jarvis-registry-user"],
            scopes=user_scopes,
        )
    )
    refresh_jwt = _mint_refresh_cookie(
        groups=["jarvis-registry-admin"],
        scopes=map_groups_to_scopes(["jarvis-registry-admin"]),
    )
    client = _build_refresh_client(resolver, refresh_jwt)

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 200
    resolver.resolve.assert_awaited_once_with(_REFRESH_USER_ID)
    cookies = _cookies_from_test_response(resp)
    access_claims = verify_access_token(cookies[settings.session_cookie_name].value)
    refresh_claims = verify_refresh_token(cookies[settings.refresh_cookie_name].value)
    assert access_claims is not None
    assert refresh_claims is not None

    expected_scopes = set(user_scopes) - {"mcp-proxy-ops", "a2a-proxy-ops"}
    for claims in (access_claims, refresh_claims):
        granted = set(claims["scope"].split())
        assert granted == expected_scopes
        assert claims["groups"] == ["jarvis-registry-user"]
        assert "acl-write" not in granted
        assert "system-ops" not in granted
        assert "federations-write" not in granted


@pytest.mark.unit
def test_refresh_promoted_user_widens_scopes_excluding_proxy_ops() -> None:
    admin_scopes = map_groups_to_scopes(["jarvis-registry-admin"])
    resolver = Mock()
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=_make_user(role="ADMIN", email="alice@example.com"),
            scope_groups=["jarvis-registry-admin"],
            scopes=admin_scopes,
        )
    )
    refresh_jwt = _mint_refresh_cookie(
        groups=["jarvis-registry-user"],
        scopes=map_groups_to_scopes(["jarvis-registry-user"]),
    )
    client = _build_refresh_client(resolver, refresh_jwt)

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 200
    cookies = _cookies_from_test_response(resp)
    access_claims = verify_access_token(cookies[settings.session_cookie_name].value)
    assert access_claims is not None

    granted = set(access_claims["scope"].split())
    assert granted == set(admin_scopes) - {"mcp-proxy-ops", "a2a-proxy-ops"}
    assert {"acl-write", "system-ops", "federations-write"}.issubset(granted)
    assert "mcp-proxy-ops" not in granted
    assert "a2a-proxy-ops" not in granted
    assert access_claims["groups"] == ["jarvis-registry-admin"]


@pytest.mark.unit
def test_refresh_deleted_user_returns_401_and_clears_cookies() -> None:
    resolver = Mock()
    resolver.resolve = AsyncMock(side_effect=UserNoLongerAuthorizedError("User not found"))
    client = _build_refresh_client(resolver, _mint_refresh_cookie())

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 401
    assert resp.json() == {"detail": "Session expired, please log in again"}
    _assert_auth_cookies_cleared(resp)


@pytest.mark.unit
def test_refresh_lookup_unavailable_returns_503_without_clearing_cookies() -> None:
    resolver = Mock()
    resolver.resolve = AsyncMock(side_effect=AuthorizationLookupUnavailableError("IdP timeout"))
    client = _build_refresh_client(resolver, _mint_refresh_cookie())

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 503
    assert resp.json() == {"detail": "Identity provider is temporarily unavailable"}
    assert resp.headers.get_list("set-cookie") == []


@pytest.mark.unit
@pytest.mark.parametrize("resolved_scopes", [[], ["mcp-proxy-ops", "a2a-proxy-ops"]])
def test_refresh_zero_scopes_returns_401_and_clears_cookies(resolved_scopes: list[str]) -> None:
    resolver = Mock()
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=_make_user(),
            scope_groups=[],
            scopes=resolved_scopes,
        )
    )
    client = _build_refresh_client(resolver, _mint_refresh_cookie())

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 401
    assert resp.json() == {"detail": "No permissions are currently assigned to this account"}
    _assert_auth_cookies_cleared(resp)


@pytest.mark.unit
def test_refresh_updates_role_and_email_from_user_document() -> None:
    fixed_start = int(time.time()) - 7200
    resolver = Mock()
    resolver.resolve = AsyncMock(
        return_value=CurrentAuthorization(
            user=_make_user(role="ADMIN", email="fresh@example.com"),
            scope_groups=["jarvis-registry-user"],
            scopes=map_groups_to_scopes(["jarvis-registry-user"]),
        )
    )
    refresh_jwt = _mint_refresh_cookie(
        username="alice",
        auth_method="oauth2",
        provider="entra",
        role="user",
        email="stale@example.com",
        session_started_at=fixed_start,
    )
    client = _build_refresh_client(resolver, refresh_jwt)

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 200
    cookies = _cookies_from_test_response(resp)
    access_claims = verify_access_token(cookies[settings.session_cookie_name].value)
    refresh_claims = verify_refresh_token(cookies[settings.refresh_cookie_name].value)
    assert access_claims is not None
    assert refresh_claims is not None
    for claims in (access_claims, refresh_claims):
        assert claims["role"] == "ADMIN"
        assert claims["email"] == "fresh@example.com"
        assert claims["preferred_username"] == "alice"
        assert claims["auth_method"] == "oauth2"
        assert claims["provider"] == "entra"
    assert refresh_claims["session_started_at"] == fixed_start


@pytest.mark.unit
def test_refresh_after_absolute_session_cap_returns_401_without_calling_resolver() -> None:
    resolver = Mock()
    resolver.resolve = AsyncMock()
    expired_start = int(time.time()) - (15 * 86400)
    client = _build_refresh_client(resolver, _mint_refresh_cookie(session_started_at=expired_start))

    resp = client.post("/redirect/refresh")

    assert resp.status_code == 401
    assert resp.json() == {"detail": "Session expired, please log in again"}
    _assert_auth_cookies_cleared(resp)
    resolver.resolve.assert_not_awaited()

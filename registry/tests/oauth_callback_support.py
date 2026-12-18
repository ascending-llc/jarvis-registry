"""Shared inputs and cookie assertions for OAuth and session tests."""

import hashlib
from http.cookies import SimpleCookie

from fastapi import Response
from httpx2 import AsyncClient
from httpx2 import Response as ClientResponse

from registry.constants import MAX_RETURN_PATH_LENGTH
from registry.core.config import settings
from registry.core.cookies import CSRF_COOKIE_NAME, REFRESH_COOKIE_NAME, SESSION_COOKIE_NAME
from registry_pkgs.core.jwt_tokens import mint_crud_session_token


def full_length_callback(path: str) -> str:
    code = hashlib.shake_256(b"test-code").hexdigest(MAX_RETURN_PATH_LENGTH // 2)
    return f"{path}?state=callback-state&code=example%2Bcode{code}"[:MAX_RETURN_PATH_LENGTH]


def sign_in(client: AsyncClient, user_id: str, scope: str) -> None:
    token = mint_crud_session_token(
        settings.jwt_token_config,
        subject=user_id,
        token_type="access_token",
        expires_in_seconds=300,
        extra_claims={"scope": scope},
    )
    client.cookies.set(SESSION_COOKIE_NAME, token)


def cookies_from_response(response: Response | ClientResponse) -> SimpleCookie:
    cookies = SimpleCookie()
    headers = (
        response.headers.getlist("set-cookie")
        if isinstance(response, Response)
        else response.headers.get_list("set-cookie")
    )
    for header in headers:
        cookies.load(header)
    return cookies


def assert_cookie_policy(cookies: SimpleCookie, expected_ages: dict[str, int]) -> None:
    assert cookies.keys() == expected_ages.keys()
    for name, max_age in expected_ages.items():
        cookie = cookies[name]
        assert name.startswith("__Host-") is settings.session_cookie_secure
        assert bool(cookie["secure"]) is settings.session_cookie_secure
        assert bool(cookie["httponly"]) is (name != CSRF_COOKIE_NAME)
        assert cookie["samesite"] == "lax"
        assert cookie["path"] == "/"
        assert not cookie["domain"]
        assert cookie["max-age"] == str(max_age)
        assert bool(cookie.value) is (max_age > 0)


def assert_auth_cookies_cleared(response: Response | ClientResponse) -> None:
    assert_cookie_policy(
        cookies_from_response(response), {SESSION_COOKIE_NAME: 0, REFRESH_COOKIE_NAME: 0, CSRF_COOKIE_NAME: 0}
    )

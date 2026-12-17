from http.cookies import SimpleCookie

import pytest
from fastapi import Response

from auth_server.core.config import settings
from auth_server.core.cookies import (
    CONSENT_NONCE_COOKIE_NAME,
    TEMP_SESSION_COOKIE_NAME,
    delete_flow_cookie,
    flow_cookie_name,
    set_flow_cookie,
)

pytestmark = pytest.mark.unit


def test_flow_cookie_names() -> None:
    assert flow_cookie_name("example", secure=True) == "__Host-example"
    assert flow_cookie_name("example", secure=False) == "example"
    prefix = "__Host-" if settings.session_cookie_secure else ""
    assert f"{prefix}oauth2_temp_session" == TEMP_SESSION_COOKIE_NAME
    assert f"{prefix}oauth2_consent_nonce" == CONSENT_NONCE_COOKIE_NAME


@pytest.mark.parametrize("secure", [True, False])
def test_set_and_delete_flow_cookie(monkeypatch: pytest.MonkeyPatch, secure: bool) -> None:
    monkeypatch.setattr(settings, "session_cookie_secure", secure)
    name = flow_cookie_name("example", secure)
    created, deleted = Response(), Response()
    set_flow_cookie(created, name, "value", max_age=123)
    delete_flow_cookie(deleted, name)

    for response, value, max_age in [(created, "value", "123"), (deleted, "", "0")]:
        cookie = SimpleCookie(response.headers["set-cookie"])[name]
        assert cookie.value == value
        assert cookie["max-age"] == max_age
        assert bool(cookie["secure"]) is secure
        assert cookie["httponly"]
        assert cookie["samesite"] == "lax"
        assert cookie["path"] == "/"
        assert not cookie["domain"]

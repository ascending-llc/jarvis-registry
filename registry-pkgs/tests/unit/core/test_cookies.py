from http.cookies import SimpleCookie

import pytest
from fastapi import Response

from registry_pkgs.core.cookies import delete_host_cookie, host_cookie_name, set_host_cookie

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("secure", "name"), [(True, "__Host-example"), (False, "example")])
@pytest.mark.parametrize("httponly", [True, False])
def test_host_cookie_round_trip(secure: bool, name: str, httponly: bool) -> None:
    assert host_cookie_name("example", secure) == name

    created, deleted = Response(), Response()
    set_host_cookie(created, name, "value", max_age=123, secure=secure, httponly=httponly)
    delete_host_cookie(deleted, name, secure=secure, httponly=httponly)

    for response, value, max_age in [(created, "value", "123"), (deleted, "", "0")]:
        cookie = SimpleCookie(response.headers["set-cookie"])[name]
        assert cookie.value == value
        assert cookie["max-age"] == max_age
        assert bool(cookie["secure"]) is secure
        assert bool(cookie["httponly"]) is httponly
        assert cookie["samesite"] == "lax"
        assert cookie["path"] == "/"
        assert not cookie["domain"]

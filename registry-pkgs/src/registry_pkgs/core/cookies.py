"""Shared policy for host-bound cookies in Registry and Auth Server."""

from fastapi import Response

HOST_COOKIE_PREFIX = "__Host-"


def host_cookie_name(base: str, secure: bool) -> str:
    return f"{HOST_COOKIE_PREFIX}{base}" if secure else base


def set_host_cookie(
    response: Response,
    name: str,
    value: str,
    max_age: int,
    *,
    secure: bool,
    httponly: bool = True,
) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        secure=secure,
        httponly=httponly,
        samesite="lax",
        path="/",
    )


def delete_host_cookie(response: Response, name: str, *, secure: bool, httponly: bool = True) -> None:
    # Browsers enforce __Host- restrictions even on an expiring Set-Cookie.
    response.delete_cookie(
        key=name,
        secure=secure,
        httponly=httponly,
        samesite="lax",
        path="/",
    )

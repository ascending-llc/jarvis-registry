"""Cookie policy for temporary OAuth sessions and consent requests."""

from fastapi import Response

from .config import settings

HOST_COOKIE_PREFIX = "__Host-"
TEMP_SESSION_COOKIE_BASE = "oauth2_temp_session"
CONSENT_NONCE_COOKIE_BASE = "oauth2_consent_nonce"


def flow_cookie_name(base: str, secure: bool) -> str:
    return f"{HOST_COOKIE_PREFIX}{base}" if secure else base


# FastAPI binds Cookie aliases at import time. Writers and readers must use the same names.
TEMP_SESSION_COOKIE_NAME = flow_cookie_name(TEMP_SESSION_COOKIE_BASE, settings.session_cookie_secure)
CONSENT_NONCE_COOKIE_NAME = flow_cookie_name(CONSENT_NONCE_COOKIE_BASE, settings.session_cookie_secure)


def set_flow_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite="lax",
        path="/",
        domain=None,
    )


def delete_flow_cookie(response: Response, name: str) -> None:
    # Browsers enforce __Host- restrictions even on an expiring Set-Cookie.
    response.delete_cookie(
        key=name,
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite="lax",
        path="/",
        domain=None,
    )

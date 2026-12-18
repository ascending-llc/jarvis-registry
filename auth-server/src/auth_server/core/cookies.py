"""Cookie policy for temporary OAuth sessions and consent requests."""

from fastapi import Response

from registry_pkgs.core.cookies import delete_host_cookie, host_cookie_name, set_host_cookie

from .config import settings

TEMP_SESSION_COOKIE_BASE = "oauth2_temp_session"
CONSENT_NONCE_COOKIE_BASE = "oauth2_consent_nonce"

# FastAPI binds Cookie aliases at import time. Writers and readers must use the same names.
TEMP_SESSION_COOKIE_NAME = host_cookie_name(TEMP_SESSION_COOKIE_BASE, settings.session_cookie_secure)
CONSENT_NONCE_COOKIE_NAME = host_cookie_name(CONSENT_NONCE_COOKIE_BASE, settings.session_cookie_secure)


def set_flow_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    set_host_cookie(response, name, value, max_age, secure=settings.session_cookie_secure)


def delete_flow_cookie(response: Response, name: str) -> None:
    delete_host_cookie(response, name, secure=settings.session_cookie_secure)

"""OpenAPI declarations for browser-based OAuth callbacks."""

from typing import Any

from ...constants import OPENAPI_SESSION_COOKIE_SCHEME

CALLBACK_OPENAPI = {"security": [{OPENAPI_SESSION_COOKIE_SCHEME: []}]}
CALLBACK_STATE_DESCRIPTION = "Opaque state issued by Registry and returned unchanged by the OAuth provider."
LOGIN_REDIRECT = "Redirect to sign in, or to the login_required page if the return path is too long."


def callback_responses(scope: str, *, result: str, found: str = LOGIN_REDIRECT) -> dict[int | str, dict[str, Any]]:
    headers = {"Location": {"schema": {"type": "string", "format": "uri"}}}
    return {
        302: {"description": found, "headers": headers},
        307: {"description": result, "headers": headers},
        403: {
            "description": f"The Registry session lacks the {scope} scope.",
            "content": {"application/json": {"example": {"detail": "Insufficient permissions"}}},
        },
    }

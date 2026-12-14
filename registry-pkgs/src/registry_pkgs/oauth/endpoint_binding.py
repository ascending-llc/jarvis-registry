"""Shared definition of MCP server config fields that bind credentials to endpoints.

Single source of truth for:
- PATCH owner-gate and credential re-entry checks (AS-2079);
- per-user OAuth token endpoint fingerprints and migration (AS-2080);
- reserved OAuth authorization query parameters rejected at request validation and runtime.
"""

from collections.abc import Mapping
from typing import Any

# Stored (snake_case) config paths that decide where credentials or OAuth flows are sent.
ENDPOINT_FIELDS: tuple[tuple[str, ...], ...] = (
    ("url",),
    ("oauth", "authorization_url"),
    ("oauth", "token_url"),
    ("oauth", "issuer"),
    ("oauth", "resource"),
    ("oauth", "additional_params"),
)

# Lowercase OAuth authorization parameters that protect CSRF, PKCE, and code delivery.
RESERVED_AUTHORIZATION_PARAMS: frozenset[str] = frozenset(
    {
        "state",
        "code_challenge",
        "code_challenge_method",
        "redirect_uri",
        "client_id",
        "response_type",
    }
)


def _get_nested(config: Mapping[str, Any] | None, path: tuple[str, ...]) -> Any:
    current: Any = config
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _normalize_value(value: Any) -> Any:
    """Normalize empty/falsy values to None (same rule as oauth_service._none_if_empty)."""
    return value or None


def endpoint_fields_changed(
    old_config: Mapping[str, Any] | None,
    new_config: Mapping[str, Any] | None,
) -> list[str]:
    """Return dotted snake_case paths whose effective endpoint values differ.

    Inputs must be stored (snake_case, post-merge) config dicts, never raw request payloads.
    ``None``, missing, ``""``, and ``{}`` compare equal; dict values compare by content
    regardless of key order.
    """
    changed: list[str] = []
    for path in ENDPOINT_FIELDS:
        old_val = _normalize_value(_get_nested(old_config, path))
        new_val = _normalize_value(_get_nested(new_config, path))
        if old_val != new_val:
            changed.append(".".join(path))
    return changed

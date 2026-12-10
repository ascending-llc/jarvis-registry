"""Fixed, content-free descriptions and safe log formatters for upstream failures."""

import json

import httpx2
from a2a.client import A2AClientJSONError
from pydantic import ValidationError

from registry_pkgs.core import a2a_http

UPSTREAM_LOG_BODY_LIMIT = 500


def _extract_status_code(exc: BaseException) -> int | None:
    """Return an integer HTTP status code attached directly or via ``response``."""
    direct = getattr(exc, "status_code", None)
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct
    response = getattr(exc, "response", None)
    if response is not None:
        resp_code = getattr(response, "status_code", None)
        if isinstance(resp_code, int) and not isinstance(resp_code, bool):
            return resp_code
    return None


def describe_upstream_failure(exc: BaseException) -> str:
    """Return a fixed, content-free description of an upstream failure.

    Never embeds exception messages or upstream response bodies so the result is safe
    to include in API responses and persisted error fields.
    """
    status_code = _extract_status_code(exc)
    if status_code is not None:
        return f"upstream returned HTTP {status_code}"

    if isinstance(exc, (httpx2.TimeoutException, a2a_http.TimeoutException, TimeoutError)):
        return "upstream timed out"

    if isinstance(exc, (httpx2.ConnectError, a2a_http.ConnectError)):
        return "could not connect to upstream"

    if isinstance(exc, (ValidationError, json.JSONDecodeError, A2AClientJSONError)):
        return "upstream returned an invalid response"

    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        leaf: BaseException = exc
        while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
            leaf = leaf.exceptions[0]
        return describe_upstream_failure(leaf)

    return f"upstream request failed ({type(exc).__name__})"


def loggable_upstream_body(body: bytes | str, limit: int = UPSTREAM_LOG_BODY_LIMIT) -> str:
    """Format an upstream response body for single-line logging, bounded in length.

    Decodes bytes with replacement, escapes control characters via ``repr()``, and
    guarantees the returned string is at most ``limit + 2`` characters (content plus quotes).
    """
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    escaped = repr(text[:limit])
    if len(escaped) <= limit + 2:
        return escaped

    quote = escaped[0]
    inner = escaped[1:-1][:limit]
    # Avoid leaving an odd trailing run of backslashes that would escape the closing quote.
    trailing_backslashes = len(inner) - len(inner.rstrip("\\"))
    if trailing_backslashes % 2 == 1:
        inner = inner[:-1]
    return f"{quote}{inner}{quote}"

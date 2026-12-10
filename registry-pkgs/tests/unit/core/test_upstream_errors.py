"""Unit tests for registry_pkgs.core.upstream_errors."""

import json

import httpx2
import pytest
from a2a.client import A2AClientHTTPError, A2AClientJSONError
from pydantic import BaseModel, ValidationError

from registry_pkgs.core import a2a_http
from registry_pkgs.core.upstream_errors import (
    UPSTREAM_LOG_BODY_LIMIT,
    describe_upstream_failure,
    loggable_upstream_body,
)


class _SampleModel(BaseModel):
    required_field: str


def _make_validation_error() -> ValidationError:
    try:
        _SampleModel.model_validate({"SecretAccessKey": "CANARY-SECRET"})
    except ValidationError as exc:
        return exc
    raise AssertionError("Expected ValidationError")


def _make_json_decode_error() -> json.JSONDecodeError:
    try:
        json.loads("not-json-CANARY")
    except json.JSONDecodeError as exc:
        return exc
    raise AssertionError("Expected JSONDecodeError")


def _make_httpx2_status_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://example.test/resource")
    response = httpx2.Response(status, request=request, text="CANARY-BODY")
    return httpx2.HTTPStatusError("CANARY-MSG", request=request, response=response)


def _make_a2a_httpx_status_error(status: int) -> a2a_http.HTTPStatusError:
    request = a2a_http.Request("GET", "https://example.test/resource")
    response = a2a_http.Response(status, request=request, text="CANARY-BODY")
    return a2a_http.HTTPStatusError("CANARY-MSG", request=request, response=response)


class _BoolStatusError(Exception):
    status_code = True


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_make_httpx2_status_error(502), "upstream returned HTTP 502"),
        (_make_a2a_httpx_status_error(403), "upstream returned HTTP 403"),
        (A2AClientHTTPError(500, "CANARY-SECRET-BODY"), "upstream returned HTTP 500"),
        (httpx2.ReadTimeout("CANARY-TIMEOUT"), "upstream timed out"),
        (a2a_http.TimeoutException("CANARY-TIMEOUT"), "upstream timed out"),
        (TimeoutError("CANARY-TIMEOUT"), "upstream timed out"),
        (httpx2.ConnectError("CANARY-CONNECT"), "could not connect to upstream"),
        (a2a_http.ConnectError("CANARY-CONNECT"), "could not connect to upstream"),
        (_make_validation_error(), "upstream returned an invalid response"),
        (_make_json_decode_error(), "upstream returned an invalid response"),
        (
            A2AClientJSONError(f"Invalid JSON: {_make_validation_error()}"),
            "upstream returned an invalid response",
        ),
        (
            ExceptionGroup("outer", [httpx2.ConnectError("CANARY-INNER")]),
            "could not connect to upstream",
        ),
        (
            ExceptionGroup(
                "outer",
                [ExceptionGroup("inner", [_make_httpx2_status_error(503)])],
            ),
            "upstream returned HTTP 503",
        ),
        (RuntimeError("CANARY-UNEXPECTED"), "upstream request failed (RuntimeError)"),
        (_BoolStatusError("CANARY"), "upstream request failed (_BoolStatusError)"),
    ],
)
def test_describe_upstream_failure(exc: BaseException, expected: str) -> None:
    result = describe_upstream_failure(exc)
    assert result == expected
    assert "CANARY" not in result
    assert "SecretAccessKey" not in result


def test_loggable_upstream_body_truncates_plain_text() -> None:
    body = "x" * 2000
    result = loggable_upstream_body(body)
    assert len(result) <= UPSTREAM_LOG_BODY_LIMIT + 2
    assert result == repr("x" * UPSTREAM_LOG_BODY_LIMIT)


def test_loggable_upstream_body_escapes_newlines_and_stays_bounded() -> None:
    body = "line1\nline2\r\n" + ("\n" * 600)
    result = loggable_upstream_body(body)
    assert "\n" not in result
    assert "\r" not in result
    assert len(result) <= UPSTREAM_LOG_BODY_LIMIT + 2


def test_loggable_upstream_body_handles_invalid_utf8_bytes() -> None:
    raw = b"prefix-\xff\xfe-\nsuffix"
    result = loggable_upstream_body(raw)
    assert "\n" not in result
    assert "\\ufffd" in result or "\ufffd" in result
    assert len(result) <= UPSTREAM_LOG_BODY_LIMIT + 2


def test_loggable_upstream_body_does_not_end_with_dangling_backslash() -> None:
    # 500 newlines -> inner is "\\n" * 500; slicing at odd limit=5 would end on "\\"
    result = loggable_upstream_body("\n" * 10, limit=5)
    assert len(result) <= 7
    assert result == "'\\n\\n'"

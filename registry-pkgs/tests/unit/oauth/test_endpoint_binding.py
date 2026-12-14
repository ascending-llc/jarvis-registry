"""Tests for registry_pkgs.oauth.endpoint_binding."""

import pytest

from registry_pkgs.oauth.endpoint_binding import (
    ENDPOINT_FIELDS,
    RESERVED_AUTHORIZATION_PARAMS,
    endpoint_fields_changed,
)


def test_constants_contain_expected_entries() -> None:
    assert ENDPOINT_FIELDS == (
        ("url",),
        ("oauth", "authorization_url"),
        ("oauth", "token_url"),
        ("oauth", "issuer"),
        ("oauth", "resource"),
        ("oauth", "additional_params"),
    )
    assert (
        frozenset(
            {
                "state",
                "code_challenge",
                "code_challenge_method",
                "redirect_uri",
                "client_id",
                "response_type",
            }
        )
        == RESERVED_AUTHORIZATION_PARAMS
    )


@pytest.mark.parametrize(
    ("old_config", "new_config"),
    [
        ({}, {}),
        (None, {}),
        ({"url": "https://a.example/mcp"}, {"url": "https://a.example/mcp"}),
        ({"url": ""}, {}),
        ({}, {"url": ""}),
        ({"url": None}, {}),
        ({"oauth": {"token_url": ""}}, {"oauth": {}}),
        ({"oauth": {"authorization_url": None}}, {}),
        ({"oauth": {"additional_params": {}}}, {"oauth": {}}),
        ({}, {"oauth": {"additional_params": {}}}),
        (
            {"oauth": {"additional_params": {"a": "1", "b": "2"}}},
            {"oauth": {"additional_params": {"b": "2", "a": "1"}}},
        ),
        (
            {
                "url": "https://a.example/mcp",
                "title": "Old",
                "oauth": {
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                    "scope": "read",
                    "client_id": "old-id",
                },
            },
            {
                "url": "https://a.example/mcp",
                "title": "New",
                "oauth": {
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                    "scope": "read write",
                    "client_id": "new-id",
                },
            },
        ),
    ],
)
def test_endpoint_fields_changed_no_change(old_config, new_config) -> None:
    assert endpoint_fields_changed(old_config, new_config) == []


@pytest.mark.parametrize(
    ("old_config", "new_config", "expected"),
    [
        (
            {"url": "https://a.example/mcp"},
            {"url": "https://b.example/mcp"},
            ["url"],
        ),
        (
            {"oauth": {"authorization_url": "https://a.example/auth"}},
            {"oauth": {"authorization_url": "https://b.example/auth"}},
            ["oauth.authorization_url"],
        ),
        (
            {"oauth": {"token_url": "https://a.example/token"}},
            {"oauth": {"token_url": "https://b.example/token"}},
            ["oauth.token_url"],
        ),
        (
            {"oauth": {"issuer": "https://a.example"}},
            {"oauth": {"issuer": "https://b.example"}},
            ["oauth.issuer"],
        ),
        (
            {"oauth": {"resource": "https://a.example/mcp"}},
            {"oauth": {"resource": "https://b.example/mcp"}},
            ["oauth.resource"],
        ),
        (
            {"oauth": {"additional_params": {"prompt": "consent"}}},
            {"oauth": {"additional_params": {"prompt": "login"}}},
            ["oauth.additional_params"],
        ),
        (
            {"url": "https://a.example/mcp"},
            {"url": "https://a.example/mcp", "oauth": {"token_url": "https://auth.example/token"}},
            ["oauth.token_url"],
        ),
        (
            {
                "url": "https://a.example/mcp",
                "oauth": {"authorization_url": "https://a.example/auth", "token_url": "https://a.example/token"},
            },
            {
                "url": "https://b.example/mcp",
                "oauth": {"authorization_url": "https://a.example/auth", "token_url": "https://b.example/token"},
            },
            ["url", "oauth.token_url"],
        ),
    ],
)
def test_endpoint_fields_changed_detects_changes(old_config, new_config, expected) -> None:
    assert endpoint_fields_changed(old_config, new_config) == expected

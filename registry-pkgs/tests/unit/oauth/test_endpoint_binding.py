"""Tests for registry_pkgs.oauth.endpoint_binding."""

from types import SimpleNamespace

import pytest
from bson import ObjectId

from registry_pkgs.oauth.endpoint_binding import (
    ENDPOINT_BINDING_VERSION,
    ENDPOINT_FIELDS,
    RESERVED_AUTHORIZATION_PARAMS,
    endpoint_binding,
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


def _server(config: dict | None = None, *, server_id: ObjectId | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=server_id or ObjectId("65f000000000000000000001"),
        config=config if config is not None else {},
    )


def test_endpoint_binding_pinned_value() -> None:
    server = _server(
        {
            "url": "https://mcp.example.com/v1",
            "oauth": {
                "authorization_url": "https://auth.example.com/authorize",
                "token_url": "https://auth.example.com/token",
                "issuer": "https://auth.example.com",
                "resource": "https://mcp.example.com/v1",
                "additional_params": {"audience": "mcp", "prompt": "consent"},
            },
        },
        server_id=ObjectId("65f000000000000000000001"),
    )

    assert ENDPOINT_BINDING_VERSION == "v1"
    assert endpoint_binding(server) == "v1:ee17201615228a470a73da7a47f7498c381849ad67f765d9276546869f12a83a"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("config_a", "config_b"),
    [
        ({}, {"url": "", "oauth": {}}),
        ({"url": None}, {"oauth": {"token_url": "", "additional_params": {}}}),
        (
            {"url": "https://a.example/mcp", "oauth": {"additional_params": {"a": "1", "b": "2"}}},
            {"url": "https://a.example/mcp", "oauth": {"additional_params": {"b": "2", "a": "1"}}},
        ),
        (
            {"url": "https://a.example/mcp", "title": "Old", "oauth": {"client_id": "c1", "scope": "read"}},
            {"url": "https://a.example/mcp", "title": "New", "oauth": {"client_id": "c2", "scope": "read write"}},
        ),
    ],
)
def test_endpoint_binding_equal_under_normalization_and_key_order(config_a: dict, config_b: dict) -> None:
    assert endpoint_binding(_server(config_a)) == endpoint_binding(_server(config_b))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("mutated_config",),
    [
        ({"url": "https://b.example/mcp"},),
        ({"url": "https://a.example/mcp", "oauth": {"authorization_url": "https://other.example/auth"}},),
        ({"url": "https://a.example/mcp", "oauth": {"token_url": "https://other.example/token"}},),
        ({"url": "https://a.example/mcp", "oauth": {"issuer": "https://other.example"}},),
        ({"url": "https://a.example/mcp", "oauth": {"resource": "https://other.example/res"}},),
        ({"url": "https://a.example/mcp", "oauth": {"additional_params": {"prompt": "login"}}},),
    ],
)
def test_endpoint_binding_changes_when_any_endpoint_field_changes(mutated_config: dict) -> None:
    base = _server({"url": "https://a.example/mcp"})
    assert endpoint_binding(base) != endpoint_binding(_server(mutated_config))  # type: ignore[arg-type]


def test_endpoint_binding_changes_when_server_id_changes() -> None:
    config = {"url": "https://a.example/mcp"}
    server_a = _server(config, server_id=ObjectId("65f000000000000000000001"))
    server_b = _server(config, server_id=ObjectId("65f000000000000000000002"))
    assert endpoint_binding(server_a) != endpoint_binding(server_b)  # type: ignore[arg-type]

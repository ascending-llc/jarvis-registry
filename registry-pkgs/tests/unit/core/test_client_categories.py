import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from registry_pkgs.core.client_categories import (
    AUTHORIZATION_CODE_GRANT_TYPE,
    CLAUDE_DESKTOP_CLIENT_ID,
    CLAUDE_DESKTOP_REDIRECT_URI,
    DEVICE_CODE_GRANT_TYPE,
    REFRESH_TOKEN_GRANT_TYPE,
    REGISTRY_CLI_CLIENT_ID,
    STATIC_CLIENT_METADATA,
    ClientCategory,
    get_builtin_max_scopes,
    get_client_max_scopes,
    get_client_policy,
    is_consent_revocable,
    requires_app_consent,
    resolve_client_category,
    resolve_granted_scopes,
)
from registry_pkgs.core.config import JwtTokenConfig

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_KEY = _RSA_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.TraditionalOpenSSL,
    encryption_algorithm=serialization.NoEncryption(),
).decode("utf-8")
_PUBLIC_KEY = (
    _RSA_KEY.public_key()
    .public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    .decode("utf-8")
)

_REGISTRY_CLIENT_ID = "jarvis-registry-client"
_HEADLESS_AGENT_CLIENT_ID = "jarvis-headless-agent"
_ALL_SCOPES = frozenset(
    {
        "servers-read",
        "servers-write",
        "agents-read",
        "agents-write",
        "mcp-proxy-ops",
        "a2a-proxy-ops",
        "skills-read",
        "skills-write",
        "user-read",
        "system-ops",
    }
)


@pytest.mark.parametrize(
    ("category", "revocable", "requires_app"),
    [
        (ClientCategory.MCP_DCR, True, True),
        (ClientCategory.A2A_DCR, True, True),
        (ClientCategory.CLAUDE_DESKTOP, True, True),
        (ClientCategory.REGISTRY_CLI, True, True),
        (ClientCategory.UNKNOWN, True, True),
        (ClientCategory.USER_GENERATED, True, False),
        (ClientCategory.HEADLESS_AGENT, False, False),
        (ClientCategory.REGISTRY_APP, False, False),
    ],
)
def test_resource_approval_and_revocation_policy(category: ClientCategory, revocable: bool, requires_app: bool) -> None:
    assert is_consent_revocable(category) is revocable
    assert requires_app_consent(category) is requires_app


@pytest.fixture
def cfg() -> JwtTokenConfig:
    return JwtTokenConfig(
        jwt_private_key=_PRIVATE_KEY,
        jwt_public_key=_PUBLIC_KEY,
        jwt_issuer="https://jarvis.test",
        jwt_self_signed_kid="self-signed-key-v1",
        managed_agents_audience="jarvis-managed-agents",
        crud_services_audience="jarvis-crud-services",
        registry_client_id=_REGISTRY_CLIENT_ID,
        headless_agent_client_id=_HEADLESS_AGENT_CLIENT_ID,
        all_scopes=_ALL_SCOPES,
    )


@pytest.mark.parametrize(
    "client_id, expected",
    [
        (_REGISTRY_CLIENT_ID, ClientCategory.REGISTRY_APP),
        (_HEADLESS_AGENT_CLIENT_ID, ClientCategory.HEADLESS_AGENT),
        ("user-generated", ClientCategory.USER_GENERATED),
        ("jarvis-registry-cli", ClientCategory.REGISTRY_CLI),
        ("jarvis-registry-claude-desktop", ClientCategory.CLAUDE_DESKTOP),
        ("mcp-client-abc", ClientCategory.MCP_DCR),
        ("mcp-client-", ClientCategory.MCP_DCR),
        ("a2a-client-xyz", ClientCategory.A2A_DCR),
        ("a2a-client-", ClientCategory.A2A_DCR),
        ("totally-unknown", ClientCategory.UNKNOWN),
        ("", ClientCategory.UNKNOWN),
    ],
)
def test_resolve_client_category(cfg: JwtTokenConfig, client_id: str, expected: ClientCategory) -> None:
    assert resolve_client_category(client_id, cfg) == expected


# ---------------------------------------------------------------------------
# get_builtin_max_scopes
# ---------------------------------------------------------------------------


def test_unknown_ceiling_is_empty():
    assert get_builtin_max_scopes(ClientCategory.UNKNOWN, _ALL_SCOPES) == frozenset()


def test_registry_app_ceiling_excludes_proxy_ops():
    result = get_builtin_max_scopes(ClientCategory.REGISTRY_APP, _ALL_SCOPES)
    assert result == _ALL_SCOPES - {"mcp-proxy-ops", "a2a-proxy-ops"}


def test_user_generated_ceiling_equals_all():
    assert get_builtin_max_scopes(ClientCategory.USER_GENERATED, _ALL_SCOPES) == _ALL_SCOPES


@pytest.mark.parametrize(
    "category, expected",
    [
        (ClientCategory.MCP_DCR, frozenset({"mcp-proxy-ops"})),
        (ClientCategory.A2A_DCR, frozenset({"a2a-proxy-ops"})),
        (ClientCategory.HEADLESS_AGENT, frozenset({"mcp-proxy-ops", "a2a-proxy-ops"})),
        (ClientCategory.REGISTRY_CLI, frozenset({"skills-read"})),
        (ClientCategory.CLAUDE_DESKTOP, frozenset({"mcp-proxy-ops"})),
    ],
)
def test_fixed_category_ceilings(category: ClientCategory, expected: frozenset[str]) -> None:
    assert get_builtin_max_scopes(category, _ALL_SCOPES) == expected


@pytest.mark.parametrize(
    "category, prefix, default_scope",
    [
        (ClientCategory.MCP_DCR, "mcp-client-", "mcp-proxy-ops"),
        (ClientCategory.A2A_DCR, "a2a-client-", "a2a-proxy-ops"),
    ],
)
def test_dcr_client_policy(category, prefix, default_scope):
    policy = get_client_policy(category)

    assert policy is not None
    assert policy.client_id_prefix == prefix
    assert policy.default_scope == default_scope
    assert policy.allowed_grant_types == (
        AUTHORIZATION_CODE_GRANT_TYPE,
        REFRESH_TOKEN_GRANT_TYPE,
    )
    assert DEVICE_CODE_GRANT_TYPE not in policy.allowed_grant_types


@pytest.mark.parametrize(
    "category, allowed_grant_types, default_scope",
    [
        (ClientCategory.REGISTRY_CLI, (DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE), "skills-read"),
        (
            ClientCategory.CLAUDE_DESKTOP,
            (AUTHORIZATION_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE),
            "mcp-proxy-ops",
        ),
    ],
)
def test_static_client_policy_is_public(
    category: ClientCategory, allowed_grant_types: tuple[str, ...], default_scope: str
) -> None:
    policy = get_client_policy(category)

    assert policy is not None
    assert policy.allowed_grant_types == allowed_grant_types
    assert policy.token_endpoint_auth_method == "none"
    assert policy.default_scope == default_scope


@pytest.mark.parametrize(
    "client_id, name, redirect_uris",
    [
        (REGISTRY_CLI_CLIENT_ID, "Jarvis Registry CLI", []),
        (CLAUDE_DESKTOP_CLIENT_ID, "Claude Desktop", [CLAUDE_DESKTOP_REDIRECT_URI]),
    ],
)
def test_static_client_metadata(client_id: str, name: str, redirect_uris: list[str]) -> None:
    metadata = STATIC_CLIENT_METADATA[client_id]
    assert metadata["client_id"] == client_id
    assert metadata["client_name"] == name
    assert metadata["redirect_uris"] == redirect_uris


def test_category_without_protocol_policy_returns_none():
    policy = get_client_policy(ClientCategory.UNKNOWN)

    assert policy is not None
    assert policy.allowed_grant_types == ()
    assert policy.max_scopes == frozenset()


@pytest.mark.parametrize(
    "client_id, expected",
    [
        (_REGISTRY_CLIENT_ID, _ALL_SCOPES - {"mcp-proxy-ops", "a2a-proxy-ops"}),
        (_HEADLESS_AGENT_CLIENT_ID, frozenset({"mcp-proxy-ops", "a2a-proxy-ops"})),
        ("user-generated", _ALL_SCOPES),
        ("jarvis-registry-cli", frozenset({"skills-read"})),
        ("jarvis-registry-claude-desktop", frozenset({"mcp-proxy-ops"})),
        ("mcp-client-abc", frozenset({"mcp-proxy-ops"})),
        ("a2a-client-xyz", frozenset({"a2a-proxy-ops"})),
        ("totally-unknown", frozenset()),
    ],
)
def test_get_client_max_scopes(cfg: JwtTokenConfig, client_id: str, expected: frozenset[str]) -> None:
    assert get_client_max_scopes(client_id, cfg) == expected


def test_resolve_granted_scopes_filters_by_ceiling(cfg):
    result = resolve_granted_scopes(
        "mcp-client-x",
        ["mcp-proxy-ops", "servers-read"],
        cfg,
    )
    assert result == ["mcp-proxy-ops"]


def test_resolve_granted_scopes_preserves_order(cfg):
    result = resolve_granted_scopes(
        "user-generated",
        ["agents-write", "servers-read", "mcp-proxy-ops"],
        cfg,
    )
    assert result == ["agents-write", "servers-read", "mcp-proxy-ops"]


def test_resolve_granted_scopes_accepts_string(cfg):
    result = resolve_granted_scopes(
        "mcp-client-x",
        "mcp-proxy-ops servers-read agents-write",
        cfg,
    )
    assert result == ["mcp-proxy-ops"]


def test_resolve_granted_scopes_unknown_returns_empty(cfg):
    result = resolve_granted_scopes(
        "totally-unknown",
        ["mcp-proxy-ops", "servers-read"],
        cfg,
    )
    assert result == []


def test_resolve_granted_scopes_empty_input(cfg):
    assert resolve_granted_scopes("mcp-client-x", [], cfg) == []
    assert resolve_granted_scopes("mcp-client-x", "", cfg) == []

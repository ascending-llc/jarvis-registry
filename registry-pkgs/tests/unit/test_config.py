import io
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values
from pydantic import ValidationError

from registry_pkgs.core.config import (
    DISABLE_DOTENV_ENV_VAR,
    REGISTRY_CLIENT_SECRET_PLACEHOLDER,
    JarvisBaseSettings,
    MongoConfig,
    MongoSettings,
)
from registry_pkgs.core.scope_groups import SCOPE_GROUP_OBJECT_ID_FIELDS, entra_scope_group_ids
from registry_pkgs.testing.fixtures import TEST_SCOPE_GROUP_OBJECT_IDS, disable_dotenv_loading


@pytest.mark.unit
@pytest.mark.parametrize(
    ("target", "path"),
    [
        ("/gateway/api/v1/mcp/a%23b/oauth/callback?code=secret&state=flow", "/gateway/api/v1/mcp/a%23b/oauth/callback"),
        ("/redirect/entra?next=%2Fcallback%3Fcode%3Dsecret%26state%3Dflow", "/redirect/entra"),
        ("/oauth2/login/entra?state=encoded-return-path", "/oauth2/login/entra"),
        ("/health", "/health"),
    ],
)
def test_access_log_keeps_request_metadata_without_query(target: str, path: str) -> None:
    settings = JarvisBaseSettings(x_jarvis_registry_import_checks="disabled")
    output = io.StringIO()
    access = logging.Logger("uvicorn.access")
    access.addHandler(logging.StreamHandler(output))
    loggers = {name: logging.Logger(name) for name in ("registry", "auth_server", "registry_pkgs")}
    loggers[access.name] = access
    with patch("logging.getLogger", side_effect=loggers.__getitem__):
        settings.configure_logging("registry")
        settings.configure_logging("auth_server")

    access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", target, "1.1", 302)
    assert output.getvalue() == f'127.0.0.1 - "GET {path} HTTP/1.1" 302\n'


@pytest.mark.unit
@patch.dict(os.environ, {"X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled"})
def test_validation_disablement(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)

    settings = JarvisBaseSettings(registry_client_secret="")

    assert settings.registry_client_secret == ""
    assert "REGISTRY_CLIENT_SECRET validation is disabled." in caplog.text
    assert "JWT_PRIVATE_KEY and JWT_PUBLIC_KEY validation is disabled." in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [None, "", "   ", REGISTRY_CLIENT_SECRET_PLACEHOLDER, f" {REGISTRY_CLIENT_SECRET_PLACEHOLDER} "],
)
def test_rejects_invalid_registry_client_secret(value: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    if value is None:
        monkeypatch.delenv("REGISTRY_CLIENT_SECRET")
    else:
        monkeypatch.setenv("REGISTRY_CLIENT_SECRET", value)

    with pytest.raises(ValidationError) as error:
        JarvisBaseSettings(x_jarvis_registry_import_checks="enabled")

    message = error.value.errors(include_input=False)[0]["msg"]
    assert "REGISTRY_CLIENT_SECRET" in message
    assert "openssl rand -hex 32" in message
    assert REGISTRY_CLIENT_SECRET_PLACEHOLDER not in message


@pytest.mark.unit
def test_registry_client_secret_preserves_whitespace() -> None:
    value = f" {os.urandom(32).hex()} "
    settings = JarvisBaseSettings(registry_client_secret=value, x_jarvis_registry_import_checks="enabled")
    assert settings.registry_client_secret == value


@pytest.mark.unit
def test_registry_client_secret_placeholder_matches_env_example() -> None:
    example = dotenv_values(Path(__file__).resolve().parents[3] / ".env.example", interpolate=False)
    assert example["REGISTRY_CLIENT_SECRET"] == REGISTRY_CLIENT_SECRET_PLACEHOLDER


@pytest.mark.unit
def test_auth_server_redis_key_prefix_default_and_env_override() -> None:
    with patch.dict(os.environ, {"X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled"}, clear=True):
        default_settings = JarvisBaseSettings(_env_file=None)
    with patch.dict(
        os.environ,
        {
            "AUTH_SERVER_REDIS_KEY_PREFIX": "jarvis-auth-server-test",
            "X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled",
        },
        clear=True,
    ):
        overridden_settings = JarvisBaseSettings(_env_file=None)

    assert default_settings.auth_server_redis_key_prefix == "jarvis-auth-server"
    assert overridden_settings.auth_server_redis_key_prefix == "jarvis-auth-server-test"


@pytest.mark.unit
def test_deployment_environment_env_override_reaches_telemetry_config() -> None:
    with patch.dict(
        os.environ,
        {
            "DEPLOYMENT_ENVIRONMENT": "demo",
            "X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled",
        },
        clear=True,
    ):
        settings = JarvisBaseSettings(_env_file=None)

    assert settings.deployment_environment == "demo"
    assert settings.telemetry_config.deployment_environment == "demo"


@pytest.mark.unit
@pytest.mark.parametrize("client_id", ["", "   ", "user-generated"])
def test_headless_agent_client_id_rejects_empty_and_interactive_values(client_id: str) -> None:
    with pytest.raises(ValidationError, match="headless_agent_client_id"):
        JarvisBaseSettings(
            headless_agent_client_id=client_id,
            x_jarvis_registry_import_checks="disabled",
        )


@pytest.mark.unit
def test_headless_agent_client_id_rejects_registry_client_id() -> None:
    client_id = "custom-registry-client"

    with pytest.raises(ValidationError, match="must not match registry_app_name"):
        JarvisBaseSettings(
            registry_app_name=client_id,
            headless_agent_client_id=client_id,
            x_jarvis_registry_import_checks="disabled",
        )


@pytest.mark.unit
def test_headless_agent_client_id_allows_custom_value_and_strips_whitespace() -> None:
    settings = JarvisBaseSettings(
        headless_agent_client_id=" custom-headless-agent ",
        x_jarvis_registry_import_checks="disabled",
    )

    assert settings.headless_agent_client_id == "custom-headless-agent"


@pytest.mark.unit
def test_jwt_token_config_carries_headless_agent_client_id_and_all_scopes() -> None:
    settings = JarvisBaseSettings(x_jarvis_registry_import_checks="disabled")
    jtc = settings.jwt_token_config
    assert jtc.headless_agent_client_id == settings.headless_agent_client_id
    assert jtc.all_scopes == frozenset(settings.scopes_list)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base_path", "expected_path"),
    [("", "/redirect"), ("/", "/redirect"), ("/gateway", "/gateway/redirect"), ("/gateway/", "/gateway/redirect")],
)
def test_registry_redirect_uri_uses_backend_url(base_path: str, expected_path: str) -> None:
    settings = JarvisBaseSettings(
        registry_url=f"http://localhost:7860{base_path}",
        registry_client_url=f"http://localhost:5173{base_path}",
        x_jarvis_registry_import_checks="disabled",
    )
    assert settings.registry_redirect_uri == f"http://localhost:7860{expected_path}"


@pytest.mark.unit
def test_registry_client_origin_strips_path() -> None:
    settings = JarvisBaseSettings(
        registry_url="https://jarvis-demo.ascendingdc.com/gateway",
        registry_client_url="https://jarvis-demo.ascendingdc.com/gateway",
        x_jarvis_registry_import_checks="disabled",
    )
    assert settings.registry_client_origin == "https://jarvis-demo.ascendingdc.com"


@pytest.mark.unit
def test_registry_client_origin_keeps_port() -> None:
    settings = JarvisBaseSettings(
        registry_url="http://localhost:7860",
        registry_client_url="http://localhost:5173",
        x_jarvis_registry_import_checks="disabled",
    )
    assert settings.registry_client_origin == "http://localhost:5173"


def test_dotenv_in_current_directory_is_ignored_when_disabled(tmp_path, monkeypatch) -> None:
    # conftest's bootstrap set JARVIS_DISABLE_DOTENV=1; a `.env` right in the working directory must not load.
    (tmp_path / ".env").write_text("DEPLOYMENT_ENVIRONMENT=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEPLOYMENT_ENVIRONMENT", raising=False)
    assert os.environ[DISABLE_DOTENV_ENV_VAR] == "1"

    assert JarvisBaseSettings(x_jarvis_registry_import_checks="disabled").deployment_environment is None


def test_dotenv_in_current_directory_loads_when_not_disabled(tmp_path, monkeypatch) -> None:
    # Control for the test above: without the switch, the same `.env` is read (local dev behavior).
    (tmp_path / ".env").write_text("DEPLOYMENT_ENVIRONMENT=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEPLOYMENT_ENVIRONMENT", raising=False)
    monkeypatch.delenv(DISABLE_DOTENV_ENV_VAR)

    assert JarvisBaseSettings(x_jarvis_registry_import_checks="disabled").deployment_environment == "from-dotenv"


def test_real_environment_still_wins_when_dotenv_disabled(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("DEPLOYMENT_ENVIRONMENT=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOYMENT_ENVIRONMENT", "from-env")

    assert JarvisBaseSettings(x_jarvis_registry_import_checks="disabled").deployment_environment == "from-env"


def test_disable_dotenv_loading_sets_both_guards(monkeypatch) -> None:
    monkeypatch.delenv(DISABLE_DOTENV_ENV_VAR, raising=False)
    monkeypatch.delenv("LITELLM_MODE", raising=False)

    disable_dotenv_loading()

    assert os.environ[DISABLE_DOTENV_ENV_VAR] == "1"
    assert os.environ["LITELLM_MODE"] == "PRODUCTION"


@pytest.mark.unit
def test_mongo_settings_load_without_jwt_keys() -> None:
    env = {"MONGO_URI": "mongodb://h:27017/db", "BUILD_VERSION": "x", DISABLE_DOTENV_ENV_VAR: "1"}
    with patch.dict(os.environ, env, clear=True):
        settings = MongoSettings()

    assert settings.mongo_uri == "mongodb://h:27017/db"
    assert settings.build_version == "x"
    assert settings.mongo_config == MongoConfig(mongo_uri="mongodb://h:27017/db")


@pytest.mark.unit
def test_mongo_settings_defaults() -> None:
    with patch.dict(os.environ, {DISABLE_DOTENV_ENV_VAR: "1"}, clear=True):
        settings = MongoSettings()

    assert settings.mongo_uri == "mongodb://127.0.0.1:27017/jarvis"
    assert settings.mongodb_username == ""
    assert settings.mongodb_password == ""
    assert settings.build_version == "unknown"


@pytest.mark.unit
def test_mongo_settings_respect_dotenv_switch(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("MONGO_URI=mongodb://from-dotenv:27017/db\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MONGO_URI", raising=False)

    assert MongoSettings().mongo_uri == "mongodb://127.0.0.1:27017/jarvis"
    monkeypatch.delenv(DISABLE_DOTENV_ENV_VAR)
    assert MongoSettings().mongo_uri == "mongodb://from-dotenv:27017/db"


@pytest.mark.unit
def test_jarvis_base_settings_keeps_mongo_and_build_version_surface() -> None:
    env = {
        "MONGO_URI": "mongodb://h:27017/db",
        "MONGODB_USERNAME": "u",
        "MONGODB_PASSWORD": "p",
        "BUILD_VERSION": "abc123",
        "X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled",
        DISABLE_DOTENV_ENV_VAR: "1",
    }
    with patch.dict(os.environ, env, clear=True):
        settings = JarvisBaseSettings()

    assert isinstance(settings, MongoSettings)
    assert settings.mongo_uri == "mongodb://h:27017/db"
    assert settings.mongodb_username == "u"
    assert settings.mongodb_password == "p"
    assert settings.build_version == "abc123"
    assert settings.mongo_config == MongoConfig(
        mongo_uri="mongodb://h:27017/db", mongodb_username="u", mongodb_password="p"
    )
    assert settings.telemetry_config.build_version == "abc123"


@pytest.mark.unit
def test_jarvis_base_settings_still_validates_jwt_keys() -> None:
    with (
        patch.dict(os.environ, {"SECRET_KEY": "s", "CREDS_KEY": "ab", DISABLE_DOTENV_ENV_VAR: "1"}, clear=True),
        pytest.raises(ValidationError, match="JWT_PRIVATE_KEY and JWT_PUBLIC_KEY must be provided"),
    ):
        JarvisBaseSettings()


@pytest.mark.unit
@pytest.mark.parametrize(("value", "expected"), [("entra", "entra"), ("google", "google"), ("Entra", "entra")])
def test_auth_provider_accepts_entra_and_google_lowercased(value: str, expected: str) -> None:
    settings = JarvisBaseSettings(auth_provider=value, x_jarvis_registry_import_checks="disabled")

    assert settings.auth_provider == expected


@pytest.mark.unit
@pytest.mark.parametrize("value", ["keycloak", "cognito"])
def test_auth_provider_rejects_removed_providers(value: str) -> None:
    with pytest.raises(ValidationError, match="auth_provider must be one of"):
        JarvisBaseSettings(auth_provider=value, x_jarvis_registry_import_checks="disabled")


@pytest.mark.unit
def test_auth_provider_env_keycloak_raises() -> None:
    env = {"AUTH_PROVIDER": "keycloak", "X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled", DISABLE_DOTENV_ENV_VAR: "1"}
    with patch.dict(os.environ, env, clear=True), pytest.raises(ValidationError, match="auth_provider"):
        JarvisBaseSettings()


@pytest.mark.unit
@pytest.mark.parametrize("field", SCOPE_GROUP_OBJECT_ID_FIELDS.values())
@pytest.mark.parametrize("value", [None, "", "  ", "not-a-uuid"])
def test_entra_scope_group_settings_reject_missing_or_invalid_binding(field: str, value: str | None) -> None:
    with pytest.raises(ValidationError, match=field.upper()):
        JarvisBaseSettings(**(TEST_SCOPE_GROUP_OBJECT_IDS | {field: value}), x_jarvis_registry_import_checks="enabled")


@pytest.mark.unit
def test_entra_scope_group_settings_reject_duplicate_ids_after_normalization() -> None:
    values = dict(TEST_SCOPE_GROUP_OBJECT_IDS)
    fields = list(values)
    values[fields[1]] = values[fields[0]].upper().replace("-", "")
    with pytest.raises(ValidationError, match="distinct") as error:
        JarvisBaseSettings(**values, x_jarvis_registry_import_checks="enabled")
    assert fields[0].upper() in str(error.value)
    assert fields[1].upper() in str(error.value)


@pytest.mark.unit
def test_entra_scope_group_settings_store_canonical_ids() -> None:
    values = {field: value.upper() for field, value in TEST_SCOPE_GROUP_OBJECT_IDS.items()}
    settings = JarvisBaseSettings(**values, x_jarvis_registry_import_checks="enabled")
    assert {field: getattr(settings, field) for field in values} == TEST_SCOPE_GROUP_OBJECT_IDS


@pytest.mark.unit
def test_google_settings_do_not_require_entra_scope_group_ids() -> None:
    settings = JarvisBaseSettings(
        auth_provider="google",
        google_allowed_hd="example.com",
        x_jarvis_registry_import_checks="enabled",
        **dict.fromkeys(SCOPE_GROUP_OBJECT_ID_FIELDS.values()),
    )
    assert settings.google_allowed_hd == "example.com"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["not-a-uuid", "partial"])
def test_google_settings_validate_any_configured_entra_binding(value: str) -> None:
    """Dual-provider pods resolve Entra resume scopes from these, so partial or bad sets fail fast."""
    fields = list(SCOPE_GROUP_OBJECT_ID_FIELDS.values())
    values = dict.fromkeys(fields)
    values[fields[0]] = TEST_SCOPE_GROUP_OBJECT_IDS[fields[0]] if value == "partial" else value
    with pytest.raises(ValidationError, match=fields[1].upper() if value == "partial" else fields[0].upper()):
        JarvisBaseSettings(auth_provider="google", x_jarvis_registry_import_checks="enabled", **values)


@pytest.mark.unit
def test_google_settings_normalize_configured_entra_bindings() -> None:
    values = {field: value.upper() for field, value in TEST_SCOPE_GROUP_OBJECT_IDS.items()}
    settings = JarvisBaseSettings(auth_provider="google", x_jarvis_registry_import_checks="enabled", **values)
    assert {field: getattr(settings, field) for field in values} == TEST_SCOPE_GROUP_OBJECT_IDS


@pytest.mark.unit
def test_google_settings_treat_blank_entra_bindings_as_unset() -> None:
    settings = JarvisBaseSettings(
        auth_provider="google",
        x_jarvis_registry_import_checks="enabled",
        **dict.fromkeys(SCOPE_GROUP_OBJECT_ID_FIELDS.values(), " "),
    )
    assert entra_scope_group_ids(settings) == {}


@pytest.mark.unit
def test_import_checks_disable_scope_group_validation() -> None:
    settings = JarvisBaseSettings(
        x_jarvis_registry_import_checks="disabled", **dict.fromkeys(SCOPE_GROUP_OBJECT_ID_FIELDS.values())
    )
    assert settings.jarvis_registry_admin_group_object_id is None


@pytest.mark.unit
@pytest.mark.parametrize("import_checks", ["enabled", "disabled"])
@pytest.mark.parametrize(
    ("value", "expected"), [("C046psxkn", "C046psxkn"), (" C046psxkn ", "C046psxkn"), ("", ""), ("  ", "")]
)
def test_google_customer_id_accepts_valid_or_blank(import_checks: str, value: str, expected: str) -> None:
    settings = JarvisBaseSettings(
        google_customer_id=value, x_jarvis_registry_import_checks=import_checks, **TEST_SCOPE_GROUP_OBJECT_IDS
    )
    assert settings.google_customer_id == expected


@pytest.mark.unit
@pytest.mark.parametrize("import_checks", ["enabled", "disabled"])
@pytest.mark.parametrize("value", ["c046psxkn", "C1' || true", "C", "C04 6psxkn"])
def test_google_customer_id_rejects_malformed(import_checks: str, value: str) -> None:
    """The value is interpolated into a CEL query, so it fails at startup whatever the import-check mode."""
    with pytest.raises(ValidationError, match="GOOGLE_CUSTOMER_ID must start with 'C'"):
        JarvisBaseSettings(
            google_customer_id=value, x_jarvis_registry_import_checks=import_checks, **TEST_SCOPE_GROUP_OBJECT_IDS
        )


@pytest.mark.unit
class TestValidateEntraGroupSync:
    """`_validate_entra_group_sync` enforces Entra credentials only when AUTH_PROVIDER=entra and sync is on."""

    def test_entra_group_sync_defaults_to_true(self) -> None:
        settings = JarvisBaseSettings(_env_file=None, x_jarvis_registry_import_checks="disabled")
        assert settings.entra_group_sync_enabled is True

    def test_google_provider_without_entra_credentials_passes(self) -> None:
        settings = JarvisBaseSettings(
            _env_file=None,
            auth_provider="google",
            entra_tenant_id=None,
            entra_client_id=None,
            entra_client_secret=None,
            x_jarvis_registry_import_checks="enabled",
            **dict.fromkeys(SCOPE_GROUP_OBJECT_ID_FIELDS.values()),
        )
        assert settings.entra_group_sync_enabled is True
        assert settings.entra_client_secret is None

    def test_sync_off_without_entra_credentials_passes(self) -> None:
        settings = JarvisBaseSettings(
            _env_file=None,
            auth_provider="entra",
            entra_group_sync_enabled=False,
            entra_tenant_id=None,
            entra_client_id=None,
            entra_client_secret=None,
            x_jarvis_registry_import_checks="enabled",
            **TEST_SCOPE_GROUP_OBJECT_IDS,
        )
        assert settings.entra_group_sync_enabled is False

    @pytest.mark.parametrize(
        ("field", "env_name"),
        [
            ("entra_tenant_id", "ENTRA_TENANT_ID"),
            ("entra_client_id", "ENTRA_CLIENT_ID"),
            ("entra_client_secret", "ENTRA_CLIENT_SECRET"),
        ],
    )
    def test_sync_on_with_one_missing_names_only_that_variable(self, field: str, env_name: str) -> None:
        creds: dict[str, str | None] = {
            "entra_tenant_id": "tenant-id",
            "entra_client_id": "client-id",
            "entra_client_secret": "client-secret",
        }
        creds[field] = None
        with pytest.raises(ValidationError) as exc_info:
            JarvisBaseSettings(
                _env_file=None,
                auth_provider="entra",
                entra_group_sync_enabled=True,
                x_jarvis_registry_import_checks="enabled",
                **TEST_SCOPE_GROUP_OBJECT_IDS,
                **creds,
            )

        message = str(exc_info.value)
        assert f"ENTRA_GROUP_SYNC_ENABLED is true but these settings are empty: {env_name}" in message
        for other in {"ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET"} - {env_name}:
            assert other not in message

    def test_sync_on_with_blank_value_raises(self) -> None:
        with pytest.raises(ValidationError, match="these settings are empty: ENTRA_CLIENT_SECRET"):
            JarvisBaseSettings(
                _env_file=None,
                auth_provider="entra",
                entra_group_sync_enabled=True,
                entra_tenant_id="tenant-id",
                entra_client_id="client-id",
                entra_client_secret="   ",
                x_jarvis_registry_import_checks="enabled",
                **TEST_SCOPE_GROUP_OBJECT_IDS,
            )

    def test_sync_on_with_nothing_set_lists_all_missing(self) -> None:
        with pytest.raises(
            ValidationError,
            match="these settings are empty: ENTRA_TENANT_ID, ENTRA_CLIENT_ID, ENTRA_CLIENT_SECRET",
        ):
            JarvisBaseSettings(
                _env_file=None,
                auth_provider="entra",
                entra_group_sync_enabled=True,
                entra_tenant_id=None,
                entra_client_id=None,
                entra_client_secret=None,
                x_jarvis_registry_import_checks="enabled",
                **TEST_SCOPE_GROUP_OBJECT_IDS,
            )

    def test_sync_on_with_import_checks_disabled_passes(self) -> None:
        settings = JarvisBaseSettings(
            _env_file=None,
            auth_provider="entra",
            entra_group_sync_enabled=True,
            entra_tenant_id=None,
            entra_client_id=None,
            entra_client_secret=None,
            x_jarvis_registry_import_checks="disabled",
        )
        assert settings.entra_group_sync_enabled is True

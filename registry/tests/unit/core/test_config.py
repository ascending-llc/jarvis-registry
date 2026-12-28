"""
Unit tests for the configuration module.
"""

import logging
import os
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from registry.core.config import Settings
from registry_pkgs.testing.fixtures import TEST_ENTRA_SYNC_CREDENTIALS, TEST_SCOPE_GROUP_OBJECT_IDS

# Module-level RSA key pair so tests that clear os.environ still satisfy the JWT validator.
_TEST_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

_SETTINGS_ENV = {
    **{field.upper(): value for field, value in TEST_SCOPE_GROUP_OBJECT_IDS.items()},
    **TEST_ENTRA_SYNC_CREDENTIALS,
    "JWT_PRIVATE_KEY": _TEST_RSA_KEY.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode(),
    "JWT_PUBLIC_KEY": _TEST_RSA_KEY.public_key()
    .public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    .decode(),
    "TOOL_DISCOVERY_MODE": "external",
    "CREDS_KEY": os.urandom(32).hex(),
    "SECRET_KEY": os.urandom(32).hex(),
    "REGISTRY_CLIENT_SECRET": os.urandom(32).hex(),
}


@pytest.mark.unit
@pytest.mark.core
class TestSettings:
    """Test suite for Settings configuration."""

    @patch.dict(os.environ, _SETTINGS_ENV, clear=True)
    def test_default_values(self):
        """Test default configuration values."""
        # Create settings without loading .env file
        settings = Settings(_env_file=None)

        assert settings.session_cookie_secure is True
        assert settings.session_max_age_seconds == 60 * 60 * 8  # 8 hours
        assert settings.local_embeddings_model_name == "all-MiniLM-L6-v2"
        assert settings.local_embeddings_model_dimensions == 384
        assert settings.auth_server_redis_key_prefix == "jarvis-auth-server"

    @patch.dict(os.environ, _SETTINGS_ENV, clear=True)
    def test_embedding_reindex_grace_period_default_and_env_override(self):
        assert Settings(_env_file=None).embedding_reindex_grace_period_seconds == 60.0
        with patch.dict(os.environ, {**_SETTINGS_ENV, "EMBEDDING_REINDEX_GRACE_PERIOD_SECONDS": "120"}, clear=True):
            assert Settings(_env_file=None).embedding_reindex_grace_period_seconds == 120.0

    def test_embedding_reindex_grace_period_must_exceed_poll_interval(self):
        with patch.dict(os.environ, {**_SETTINGS_ENV, "EMBEDDING_REINDEX_GRACE_PERIOD_SECONDS": "1"}, clear=True):
            with pytest.raises(ValidationError):
                Settings(_env_file=None)

    def test_secret_key_required(self):
        """Test that Settings raises a validation error when SECRET_KEY is absent."""
        env_without_secret_key = {k: v for k, v in _SETTINGS_ENV.items() if k != "SECRET_KEY"}
        with patch.dict(os.environ, env_without_secret_key, clear=True):
            with pytest.raises(ValidationError, match="SECRET_KEY must be set"):
                Settings(_env_file=None)

    def test_creds_key_required(self):
        """CREDS_KEY validation is inherited from JarvisBaseSettings (lifted from Settings)."""
        env_without_creds_key = {k: v for k, v in _SETTINGS_ENV.items() if k != "CREDS_KEY"}
        with patch.dict(os.environ, env_without_creds_key, clear=True):
            with pytest.raises(ValidationError, match="CREDS_KEY must be set"):
                Settings(_env_file=None)

    def test_creds_key_must_be_hex(self):
        with patch.dict(os.environ, {**_SETTINGS_ENV, "CREDS_KEY": "not-hex"}, clear=True):
            with pytest.raises(ValidationError, match="CREDS_KEY must be a valid hex string"):
                Settings(_env_file=None)

    @patch.dict(os.environ, _SETTINGS_ENV, clear=True)
    def test_encryption_key_decodes_creds_key(self):
        # Trivial low-entropy key so the secret scanner does not flag the literal.
        creds_key = "00" * 16
        settings = Settings(creds_key=creds_key, _env_file=None)
        assert settings.encryption_key == bytes.fromhex(creds_key)

    @patch.dict(os.environ, _SETTINGS_ENV, clear=True)
    def test_custom_secret_key(self):
        """Test using custom secret key."""
        custom_key = "my-custom-secret-key"
        settings = Settings(secret_key=custom_key, _env_file=None)

        assert settings.secret_key == custom_key

    @patch.dict(
        "os.environ",
        {
            **_SETTINGS_ENV,
            "SECRET_KEY": "test-secret",
            "LOCAL_EMBEDDINGS_MODEL_NAME": "test-model",
            "AUTH_SERVER_REDIS_KEY_PREFIX": "jarvis-auth-server-test",
        },
    )
    def test_environment_variables(self):
        """Test that environment variables are loaded correctly."""
        settings = Settings()

        assert settings.secret_key == "test-secret"
        assert settings.local_embeddings_model_name == "test-model"
        assert settings.auth_server_redis_key_prefix == "jarvis-auth-server-test"

    def test_case_insensitive_env_vars(self):
        """Test that environment variables are case insensitive."""
        with patch.dict(os.environ, {**_SETTINGS_ENV, "secret_key": "lowercase_key"}, clear=True):
            settings = Settings()
            assert settings.secret_key == "lowercase_key"

    @pytest.mark.unit
    @patch.dict(os.environ, {**_SETTINGS_ENV, "X_JARVIS_REGISTRY_IMPORT_CHECKS": "disabled"})
    def test_validation_disablement(self, caplog) -> None:
        caplog.set_level(logging.WARNING)

        Settings()

        for key in (
            "JWT_PRIVATE_KEY and JWT_PUBLIC_KEY",
            "CREDS_KEY",
            "TOOL_DISCOVERY_MODE",
            "Entra group sync",
        ):
            assert f"{key} validation is disabled." in caplog.text

    @pytest.mark.unit
    @patch.dict(os.environ, {**_SETTINGS_ENV, "REGISTRY_CLIENT_URL": "http://localhost/gateway"})
    def test_service_urls_validation(self) -> None:
        with pytest.raises(ValueError, match="their path portion must match"):
            Settings()

    @pytest.mark.unit
    @patch.dict(
        os.environ,
        {
            **_SETTINGS_ENV,
            "REGISTRY_URL": "http://localhost/gateway/",
            "REGISTRY_CLIENT_URL": "http://localhost/gateway",
        },
    )
    def test_service_base_path_non_empty(self) -> None:
        settings = Settings()

        assert settings.service_base_path == "/gateway"

    @pytest.mark.unit
    @patch.dict(os.environ, _SETTINGS_ENV)
    def test_service_base_path_empty(self) -> None:
        settings = Settings()

        assert settings.service_base_path == ""

    @pytest.mark.parametrize(
        "legacy_keys",
        [
            {},
            {
                "AWS_BEDROCK_SONNET_AIP_ARN": "",
                "AWS_BEDROCK_REQUIRE_AIP": "true",
                "AWS_WORKFLOW_LLM_MODEL": "",
            },
        ],
    )
    def test_settings_do_not_require_legacy_workflow_model(self, legacy_keys: dict[str, str]) -> None:
        with patch.dict(os.environ, {**_SETTINGS_ENV, **legacy_keys}, clear=True):
            settings = Settings(_env_file=None)
        assert settings.aws_region == "us-east-1"


@pytest.mark.unit
@pytest.mark.core
def test_a2a_pool_defaults_are_sized_per_pool() -> None:
    """A2A calls hold a pooled connection for up to the task budget, so each pool is sized
    for how many of it exist: one shared workflow pool, one proxy pool per target agent,
    one Azure pool per federation."""
    assert Settings.model_fields["a2a_max_connections"].default == 500
    assert Settings.model_fields["a2a_max_keepalive_connections"].default == 20
    assert Settings.model_fields["a2a_proxy_max_connections"].default == 100
    assert Settings.model_fields["a2a_proxy_max_keepalive_connections"].default == 20
    assert Settings.model_fields["azure_foundry_max_connections"].default == 300
    assert Settings.model_fields["azure_foundry_max_keepalive_connections"].default == 20

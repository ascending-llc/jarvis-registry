import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from registry_pkgs.core.config import DISABLE_DOTENV_ENV_VAR
from registry_pkgs.core.scope_groups import SCOPE_GROUP_OBJECT_ID_FIELDS

TEST_SCOPE_GROUP_OBJECT_IDS: dict[str, str] = {
    field: f"a0000000-0000-4000-8000-{index:012d}"
    for index, field in enumerate(SCOPE_GROUP_OBJECT_ID_FIELDS.values(), start=1)
}

TEST_ENTRA_SYNC_CREDENTIALS: dict[str, str] = {
    "ENTRA_TENANT_ID": "test-tenant-id",
    "ENTRA_CLIENT_ID": "test-client-id",
    "ENTRA_CLIENT_SECRET": "test-client-secret",
}


def setup_test_scope_group_ids() -> None:
    """Configure distinct, deterministic Entra group bindings before importing application settings."""
    for field, object_id in TEST_SCOPE_GROUP_OBJECT_IDS.items():
        os.environ[field.upper()] = object_id


def setup_test_entra_sync_credentials() -> None:
    """Configure deterministic Entra app-only credentials before importing application settings."""
    for name, value in TEST_ENTRA_SYNC_CREDENTIALS.items():
        os.environ[name] = value


def disable_dotenv_loading() -> None:
    """Stop every test from reading a developer's `.env`. Call at the top of ``conftest.py``, before any app import.

    Two loaders are closed:
    - ``JarvisBaseSettings`` has ``env_file=".env"``, resolved against the current directory, so a run from
      the repo root would read the root `.env`. ``JARVIS_DISABLE_DOTENV=1`` drops that source.
    - In its default "DEV" mode, ``import litellm`` calls ``dotenv.load_dotenv()``, which walks up from the
      ``.venv`` to the repo-root `.env` and copies it into ``os.environ``. ``LITELLM_MODE=PRODUCTION``
      skips that; it must be set before anything imports litellm.
    """
    os.environ[DISABLE_DOTENV_ENV_VAR] = "1"
    os.environ["LITELLM_MODE"] = "PRODUCTION"


def setup_test_rsa_keys() -> rsa.RSAPrivateKey:
    """Generate a test RSA key pair and set ``JWT_PRIVATE_KEY`` / ``JWT_PUBLIC_KEY``.

    Call this at the top of ``conftest.py`` (before any app import) so that
    ``Settings()`` instantiation does not fail on missing JWT secrets.

    Returns the private key so tests can reuse it for fixtures (e.g. signing
    custom tokens).
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    os.environ["JWT_PRIVATE_KEY"] = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    os.environ["JWT_PUBLIC_KEY"] = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )

    return key


def setup_registry_test_env() -> rsa.RSAPrivateKey:
    """Bootstrap all environment variables required by ``registry.Settings()``.

    Covers:
    - ``JWT_PRIVATE_KEY`` / ``JWT_PUBLIC_KEY`` (RSA key pair)
    - ``CREDS_KEY`` (hex-encoded encryption key)
    - ``SECRET_KEY`` (HMAC / signing key)
    - ``REGISTRY_CLIENT_SECRET`` (Registry OAuth client secret)
    - ``TOOL_DISCOVERY_MODE`` (required validator value)
    - Four ``JARVIS_REGISTRY_*_GROUP_OBJECT_ID`` bindings

    Also calls ``disable_dotenv_loading`` so no `.env` leaks into the run.

    Returns the RSA private key for reuse in test fixtures.
    """
    disable_dotenv_loading()
    setup_test_scope_group_ids()
    setup_test_entra_sync_credentials()
    os.environ["TOOL_DISCOVERY_MODE"] = "external"
    os.environ["CREDS_KEY"] = os.urandom(32).hex()
    os.environ["SECRET_KEY"] = os.urandom(32).hex()
    os.environ["REGISTRY_CLIENT_SECRET"] = os.urandom(32).hex()
    return setup_test_rsa_keys()

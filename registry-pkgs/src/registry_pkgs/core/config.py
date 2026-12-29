from __future__ import annotations

import logging
import os
import re
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlparse

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from .scope_groups import SCOPE_GROUP_OBJECT_ID_FIELDS, validate_scope_group_object_ids
from .scopes import load_scopes_config

if TYPE_CHECKING:
    from registry_pkgs.core.egress import EgressPolicy

INTERACTIVE_TOKEN_CLIENT_ID = "user-generated"
# Public example value explicitly rejected at startup.
REGISTRY_CLIENT_SECRET_PLACEHOLDER = "use-64-char-random-hex-string"  # nosec B105

# Set to "1" to stop every JarvisEnvSettings subclass from reading a `.env` file. The test suites set it
# (registry_pkgs.testing.fixtures.disable_dotenv_loading) so a developer's local `.env` never leaks in.
DISABLE_DOTENV_ENV_VAR = "JARVIS_DISABLE_DOTENV"

# Google Workspace customer ID, e.g. C046psxkn. It is interpolated into a Cloud Identity CEL query, so anything
# else must be rejected.
GOOGLE_CUSTOMER_ID_PATTERN = re.compile(r"C[0-9A-Za-z]+")


def _strip_access_log_query(record: logging.LogRecord) -> bool:
    """Drop the entire query because login redirects can nest OAuth credentials in next or state."""
    args = record.args
    # Uvicorn passes (client, method, request target, HTTP version, status) to its access formatter.
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str) and "?" in args[2]:
        client, method, target, version, status = args
        record.args = (client, method, target.partition("?")[0], version, status)
    return True


class ChunkingConfig(BaseModel):
    max_chunk_size: int = Field(default=2048, description="Maximum size of text chunks for vectorization")
    chunk_overlap: int = Field(default=200, description="Overlap size between consecutive chunks")


class VectorConfig(BaseModel):
    vector_store_type: str = Field(default="weaviate", description="Vector database type")
    embedding_provider: str = Field(default="aws_bedrock", description="Embedding provider")
    weaviate_host: str = Field(default="127.0.0.1", description="Weaviate host address")
    weaviate_port: int = Field(default=8080, description="Weaviate port")
    weaviate_api_key: str | None = Field(default=None, description="Weaviate API key")
    weaviate_collection_prefix: str = Field(default="", description="Weaviate collection prefix")
    openai_api_key: str | None = Field(default=None, description="OpenAI API key")
    openai_model: str = Field(default="text-embedding-3-small", description="OpenAI embedding model")
    aws_region: str = Field(default="us-east-1", description="AWS region for Bedrock")
    embedding_model: str = Field(default="amazon.titan-embed-text-v2:0", description="Embedding model ID")
    aws_access_key_id: str | None = Field(default=None, description="AWS access key ID")
    aws_secret_access_key: str | None = Field(default=None, description="AWS secret access key")
    aws_session_token: str | None = Field(default=None, description="AWS session token")
    azure_openai_api_key: str | None = Field(default=None, description="Azure OpenAI API key")
    azure_openai_endpoint: str = Field(default="", description="Azure OpenAI endpoint URL")
    azure_openai_api_version: str = Field(default="2024-06-01", description="Azure OpenAI API version")
    azure_openai_resource_name: str = Field(default="", description="Azure OpenAI resource name")
    azure_openai_embedding_deployment: str = Field(default="", description="Azure OpenAI embedding deployment name")
    rerank_enabled: bool = Field(default=True, description="Enable Bedrock Cohere reranking on vector search")
    rerank_model_id: str = Field(
        default="cohere.rerank-v3-5:0", description="Bedrock Cohere rerank model ID (ARN is built from region + ID)"
    )


class MongoConfig(BaseModel):
    mongo_uri: str = Field(
        default="mongodb://127.0.0.1:27017/jarvis",
        description="MongoDB connection URI (mongodb://host:port/dbname)",
    )
    mongodb_username: str = Field(default="", description="MongoDB username")
    mongodb_password: str = Field(default="", description="MongoDB password")


class RedisConfig(BaseModel):
    redis_uri: str = Field(default="redis://registry-redis:6379/1", description="Redis connection URI")
    redis_key_prefix: str = Field(default="jarvis-registry", description="Redis key prefix")


class JwtSigningConfig(BaseModel):
    """Subset of settings required to mint short-lived service-to-service JWTs.

    Passed into workflow executors so ``registry_pkgs`` does not need to import
    the ``registry`` app's full Settings.
    """

    jwt_private_key: str = Field(description="PEM-encoded RSA private key used to sign tokens")
    jwt_issuer: str = Field(description="Issuer (`iss`) claim — the registry's public URL")
    jwt_self_signed_kid: str = Field(description="`kid` header for self-signed JWKS lookup")
    jwt_audience: str = Field(description="Default audience (`aud`) claim")
    registry_app_name: str = Field(
        default="jarvis-registry-client",
        description="Application name used as JWT subject for service-to-service calls",
    )


class JwtTokenConfig(BaseModel):
    """Everything the token-class layer (``core.jwt_tokens``) needs to mint and verify
    the two mutually-exclusive classes of self-signed JWT."""

    jwt_private_key: str = Field(description="PEM-encoded RSA private key used to sign tokens")
    jwt_public_key: str = Field(description="PEM-encoded RSA public key used to verify tokens")
    jwt_issuer: str = Field(description="Issuer (`iss`) claim — the registry's public URL")
    jwt_self_signed_kid: str = Field(description="`kid` header for self-signed JWKS lookup")
    managed_agents_audience: str = Field(description="`aud` for managed-agent (proxy / Bearer) tokens")
    crud_services_audience: str = Field(description="`aud` for CRUD session (cookie) tokens")
    registry_client_id: str = Field(description="`client_id` of the registry backend (the first-party CRUD principal)")
    headless_agent_client_id: str = Field(description="Sentinel `client_id` for non-interactive agent-vended tokens")
    all_scopes: frozenset[str] = Field(
        description="Every scope name defined in scopes.yml — used to compute open-ended category ceilings"
    )


class TelemetryConfig(BaseModel):
    otel_metrics_config_path: str = Field(default="", description="Metrics config file path")
    otel_exporter_otlp_endpoint: str = Field(
        default="http://otel-collector:4318", description="OTLP collector endpoint"
    )
    otel_prometheus_enabled: bool = Field(default=False, description="Enable Prometheus metrics endpoint")
    otel_prometheus_port: int = Field(default=9464, description="Prometheus metrics port")
    build_version: str = Field(
        default="unknown",
        description="Build identifier (release tag or commit SHA) used as the OTel service.version resource attribute",
    )
    deployment_environment: str | None = Field(
        default=None,
        description="Deployment environment used by application telemetry",
    )
    otel_gateway_token: SecretStr = Field(
        default=SecretStr(""),
        description="Optional bearer token used when the OTLP gateway requires authentication",
    )
    otel_trace_hide_inputs: bool = Field(default=True, description="Redact agent and model inputs from spans")
    otel_trace_hide_outputs: bool = Field(default=True, description="Redact agent and model outputs from spans")
    otel_trace_hide_llm_tools: bool = Field(default=True, description="Redact LLM tool definitions from spans")
    otel_trace_hide_llm_invocation_parameters: bool = Field(
        default=True,
        description="Redact LLM invocation parameters from spans",
    )


_CHARS_PER_TOKEN_ESTIMATE = 4  # rough English-text heuristic; Claude's tokenizer has no fixed char:token ratio
_WORKFLOW_LLM_CONTEXT_BUDGET_TOKENS = 900_000  # leaves ~100K tokens of headroom under Sonnet 5's 1M-token window


class WorkflowPromptSettings(BaseSettings):
    """Tuning knob for how large a compiled workflow step prompt may grow before truncation.

    Standalone `BaseSettings` rather than a `BaseModel` threaded from `JarvisBaseSettings` (unlike
    `JwtSigningConfig` and friends below): it has no required fields, so `registry_pkgs.workflows.helpers`
    can read it directly without the owning app (registry/auth-server) having to construct and pass it down.

    Default sizes to the default workflow model's context window (currently Claude Sonnet 5, 1M tokens),
    leaving headroom for the rest of the request and the model's own response.
    """

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    workflow_prompt_max_chars: int = Field(
        default=_WORKFLOW_LLM_CONTEXT_BUDGET_TOKENS * _CHARS_PER_TOKEN_ESTIMATE,
        description="Max characters a compiled workflow step prompt may reach before being truncated",
    )


class JarvisEnvSettings(BaseSettings):
    """Source policy (env vars, optional `.env`) shared by every Jarvis settings class, plus deployment-wide fields.

    Holds no required fields and runs no validation, so it can be instantiated on its own wherever the full
    `JarvisBaseSettings` (and its JWT / secret-key checks) is not needed.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Keep pydantic-settings' default source order, minus the `.env` file when it is disabled.

        `env_file` is resolved against the current directory, so without this a test run from the repo
        root would read the developer's `.env`. Checked on every instantiation, not at import.
        """
        if os.environ.get(DISABLE_DOTENV_ENV_VAR) == "1":
            return init_settings, env_settings, file_secret_settings
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    # Set in every image's Dockerfile.
    build_version: str = "unknown"


class MongoSettings(JarvisEnvSettings):
    """MongoDB connection settings. Instantiated alone by the migration runner (`registry_pkgs.migrations`)."""

    mongo_uri: str = "mongodb://127.0.0.1:27017/jarvis"
    mongodb_username: str = ""
    mongodb_password: str = ""

    @cached_property
    def mongo_config(self) -> MongoConfig:
        return MongoConfig(
            mongo_uri=self.mongo_uri,
            mongodb_username=self.mongodb_username,
            mongodb_password=self.mongodb_password,
        )


class JarvisBaseSettings(MongoSettings):
    """Shared base settings for all Jarvis services.

    Both `registry` and `auth-server` read from the same secret store (AWS Secrets Manager
    or Azure Key Vault) in every deployment, so shared fields belong here.
    """

    # ==================== Deployment ====================
    deployment_environment: str | None = None

    # ==================== OAuth Session Settings ====================
    # Note: This is the maximum time between initiating OAuth flow and completing the callback.
    # For security (CSRF protection), this should not be too long.
    # If Claude Desktop reconnection receives "session_expired", the OAuth session has expired and
    # Claude Desktop will automatically re-initiate the OAuth flow (the user may be prompted again
    # by the provider, but no manual restart of the flow is required).
    oauth_session_ttl_seconds: int = 600  # 10 minutes for OAuth2 flow (default)
    session_cookie_secure: bool = True

    # ==================== Signature (NOT related to JWT) ====================
    secret_key: str = ""

    # ==================== Encryption ====================
    # AES key (hex) for encrypting/decrypting federation and OAuth secrets. Shared across every
    # Jarvis service (all read the same secret store); see encryption_key / _validate_creds_key.
    creds_key: str = ""

    # ==================== JWT ====================
    jwt_private_key: str = ""  # PEM-encoded RSA private key (JWT_PRIVATE_KEY env var)
    jwt_public_key: str = ""  # PEM-encoded RSA public key (JWT_PUBLIC_KEY env var)
    # Outbound / service-to-service audience (registry -> external MCP / AgentCore Runtime).
    # Coupled to AgentCore-side config; do NOT reuse for inbound managed-agent / CRUD tokens.
    jwt_audience: str = "jarvis-services"
    # Inbound token-class audiences (AS-1523): managed-agent tokens (Bearer -> /proxy) vs
    # CRUD session tokens (jarvis_registry_session cookie -> non-proxy CRUD routes).
    jwt_audience_managed_agents: str = "jarvis-managed-agents"
    jwt_audience_crud_services: str = "jarvis-crud-services"
    jwt_self_signed_kid: str = "self-signed-key-v1"

    # ==================== RFC 9110 realm ====================
    # "realm" value in the WWW-Authenticate header. According to RFC 9110, it is suppose to describe
    # the resource being protected. Since we use the same value for both `registry` and `auth-server`,
    # we use a generic value like below.
    jarvis_realm: str = "jarvis-resources"

    # ==================== Auth-server Redis namespace ====================
    # Canonical Redis key prefix for auth-server's OAuth client and consent stores. Registry reads
    # those records directly, so both services must always use the same namespace.
    auth_server_redis_key_prefix: str = "jarvis-auth-server"

    # ==================== Outbound Network Policy ====================
    egress_allowed_cidrs: list[str] = []
    egress_allowed_hosts: list[str] = []

    @property
    def egress_policy(self) -> EgressPolicy:
        from registry_pkgs.core.egress import EgressPolicy

        return EgressPolicy.from_settings(self.egress_allowed_cidrs, self.egress_allowed_hosts)

    # ==================== Server URLs ====================
    auth_server_url: str = "http://localhost:8888"
    auth_server_external_url: str = "http://localhost:8888"
    auth_server_api_prefix: str = ""
    # registry_url is the URL of the registry backend service.
    registry_url: str = "http://localhost:7860"
    # registry_client_url is the URL of the frontend React app running in the Nginx container.
    registry_client_url: str = "http://localhost:5173"

    # ==================== Client ID and secret of registry as a client of auth-server ====================
    registry_app_name: str = "jarvis-registry-client"
    registry_client_secret: str = ""

    # ==================== Sentinel client ID for non-interactive agent-vended tokens ====================
    headless_agent_client_id: str = "jarvis-headless-agent"

    # ==================== Logging ====================
    log_level: str = "INFO"
    log_format: str = "%(asctime)s,p%(process)s,{%(name)s:%(lineno)d},%(levelname)s,%(message)s"

    # ==================== Telemetry ====================
    otel_metrics_config_path: str = ""
    otel_exporter_otlp_endpoint: str = "http://otel-collector:4318"
    otel_prometheus_enabled: bool = False
    otel_prometheus_port: int = 9464
    otel_gateway_token: SecretStr = SecretStr("")
    otel_trace_hide_inputs: bool = True
    otel_trace_hide_outputs: bool = True
    otel_trace_hide_llm_tools: bool = True
    otel_trace_hide_llm_invocation_parameters: bool = True

    # ==================== Auth Provider ====================
    auth_provider: str = "entra"  # entra, google

    @field_validator("auth_provider")
    @classmethod
    def validate_auth_provider(cls, v: str) -> str:
        allowed = ["entra", "google"]
        if v.lower() not in allowed:
            raise ValueError(f"auth_provider must be one of {allowed}, got '{v}'")
        return v.lower()

    # ==================== Entra ID Settings ====================
    entra_tenant_id: str | None = None
    entra_client_id: str | None = None
    entra_client_secret: str | None = None
    # Defaults to True because Jarvis Chat is in KTLO mode and new deployments are Registry-only.
    # Co-running with Jarvis Chat is safe as long as Chat runs with
    # ENTRA_ID_INCLUDE_OWNERS_AS_MEMBERS=false (its default); otherwise Chat adds owned groups
    # and Registry removes them on every sync.
    entra_group_sync_enabled: bool = True
    entra_graph_url: str = "https://graph.microsoft.com"
    jarvis_registry_admin_group_object_id: str | None = None
    jarvis_registry_power_user_group_object_id: str | None = None
    jarvis_registry_user_group_object_id: str | None = None
    jarvis_registry_read_only_group_object_id: str | None = None

    # ==================== Google Cloud Identity Groups (service account) ====================
    # Raw JSON key content for the Workspace Groups Reader service account
    google_service_account_key_json: str = ""
    google_allowed_hd: str = ""
    # Workspace customer ID (starts with "C"); limits group lookups to groups owned by that Workspace.
    google_customer_id: str = ""
    google_group_sync_enabled: bool = True

    # ==================== Model Validation ====================
    # Skip model validation if set to "disabled". Disabling should only happen for import checks in CI.
    x_jarvis_registry_import_checks: str = "enabled"

    @field_validator("headless_agent_client_id")
    @classmethod
    def _validate_headless_agent_client_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("headless_agent_client_id must not be empty")
        if normalized == INTERACTIVE_TOKEN_CLIENT_ID:
            raise ValueError(
                f"headless_agent_client_id must not use the reserved interactive client ID "
                f"'{INTERACTIVE_TOKEN_CLIENT_ID}'"
            )
        return normalized

    @field_validator("google_customer_id")
    @classmethod
    def _validate_google_customer_id(cls, value: str) -> str:
        # Not gated on x_jarvis_registry_import_checks: unset is valid, and a malformed value would alter the query.
        normalized = value.strip()
        if normalized and not GOOGLE_CUSTOMER_ID_PATTERN.fullmatch(normalized):
            raise ValueError("GOOGLE_CUSTOMER_ID must start with 'C' followed by letters or digits, e.g. C046psxkn")
        return normalized

    @model_validator(mode="after")
    def _validate_headless_agent_client_id_is_not_registry_client(self) -> Self:
        if self.headless_agent_client_id == self.registry_app_name:
            raise ValueError("headless_agent_client_id must not match registry_app_name")
        return self

    @model_validator(mode="after")
    def _validate_jwt_key_pair(self) -> Self:
        if self.x_jarvis_registry_import_checks == "disabled":
            logging.warning(
                "JWT_PRIVATE_KEY and JWT_PUBLIC_KEY validation is disabled. This should only happen in CI import checks."
            )

            return self

        private_raw = self.jwt_private_key.strip()
        public_raw = self.jwt_public_key.strip()

        if private_raw == "" or public_raw == "":
            raise ValueError("Both JWT_PRIVATE_KEY and JWT_PUBLIC_KEY must be provided.")

        try:
            private_key = load_pem_private_key(private_raw.encode(), password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm) as e:
            raise ValueError("jwt_private_key is not a valid PEM-encoded RSA private key") from e

        if not isinstance(private_key, RSAPrivateKey):
            raise ValueError("jwt_private_key must be an RSA key (not EC or another algorithm)")

        try:
            public_key = load_pem_public_key(public_raw.encode())
        except (ValueError, TypeError, UnsupportedAlgorithm) as e:
            raise ValueError("jwt_public_key is not a valid PEM-encoded RSA public key") from e

        if not isinstance(public_key, RSAPublicKey):
            raise ValueError("jwt_public_key must be an RSA key (not EC or another algorithm)")

        derived = private_key.public_key().public_numbers()
        provided = public_key.public_numbers()
        if derived.n != provided.n or derived.e != provided.e:
            raise ValueError("jwt_private_key and jwt_public_key do not form a matching RSA key pair")

        return self

    @model_validator(mode="after")
    def _validate_service_urls(self) -> Self:
        result = urlparse(self.registry_client_url)

        if result.path.rstrip("/") != self.service_base_path:
            raise ValueError(
                "When both REGISTRY_URL and REGISTRY_CLIENT_URL exist, their path portion must match after stripping trailing slash, "
                f"but they are '{self.registry_url}' and '{self.registry_client_url}' respectively."
            )

        return self

    @model_validator(mode="after")
    def _validate_secret_key(self) -> Self:
        if self.x_jarvis_registry_import_checks == "disabled":
            logging.warning("SECRET_KEY validation is disabled. This should only happen in CI import checks.")
            return self
        if not self.secret_key:
            raise ValueError("SECRET_KEY must be set.")
        return self

    @model_validator(mode="after")
    def _validate_registry_client_secret(self) -> Self:
        if self.x_jarvis_registry_import_checks == "disabled":
            logging.warning(
                "REGISTRY_CLIENT_SECRET validation is disabled. This should only happen in CI import checks."
            )
            return self
        value = self.registry_client_secret.strip()
        if not value or value == REGISTRY_CLIENT_SECRET_PLACEHOLDER:
            raise ValueError("Set REGISTRY_CLIENT_SECRET to a unique secret. Generate one with openssl rand -hex 32.")
        return self

    @model_validator(mode="after")
    def _validate_creds_key(self) -> Self:
        if self.x_jarvis_registry_import_checks == "disabled":
            logging.warning("CREDS_KEY validation is disabled. This should only happen in CI import checks.")
            return self
        if self.creds_key == "":
            raise ValueError("CREDS_KEY must be set for encryption/decryption.")
        try:
            bytes.fromhex(self.creds_key)
        except ValueError as exc:
            # Do not include the key value — it would leak (near-)secret material into logs.
            raise ValueError("CREDS_KEY must be a valid hex string.") from exc
        return self

    def _normalize_scope_group_object_ids(self) -> None:
        values = {field: getattr(self, field) for field in SCOPE_GROUP_OBJECT_ID_FIELDS.values()}
        for field, value in validate_scope_group_object_ids(values).items():
            setattr(self, field, value)

    @model_validator(mode="after")
    def _validate_entra_scope_group_object_ids(self) -> Self:
        # Any configured binding is validated whatever AUTH_PROVIDER is: dual-provider deployments
        # (AUTH_PROVIDER=google, ENTRA_ENABLED=true) resolve Entra users' scopes on workflow resume
        # from these values, so a partial or malformed set must fail at startup.
        configured = any((getattr(self, field) or "").strip() for field in SCOPE_GROUP_OBJECT_ID_FIELDS.values())
        if (self.auth_provider == "entra" or configured) and self.x_jarvis_registry_import_checks != "disabled":
            self._normalize_scope_group_object_ids()
        return self

    @model_validator(mode="after")
    def _validate_entra_group_sync(self) -> Self:
        if self.x_jarvis_registry_import_checks == "disabled":
            logging.warning("Entra group sync validation is disabled. This should only happen in CI import checks.")
            return self

        if not self.entra_group_sync_enabled or self.auth_provider != "entra":
            return self

        required = {
            "ENTRA_TENANT_ID": self.entra_tenant_id,
            "ENTRA_CLIENT_ID": self.entra_client_id,
            "ENTRA_CLIENT_SECRET": self.entra_client_secret,
        }
        missing = [name for name, value in required.items() if value is None or not value.strip()]
        if missing:
            raise ValueError(f"ENTRA_GROUP_SYNC_ENABLED is true but these settings are empty: {', '.join(missing)}")

        return self

    @cached_property
    def encryption_key(self) -> bytes:
        return bytes.fromhex(self.creds_key)

    def model_post_init(self, __context: Any) -> None:
        if self.auth_server_api_prefix:
            prefix = self.auth_server_api_prefix.rstrip("/")
            if not self.auth_server_url.endswith(prefix):
                self.auth_server_url = f"{self.auth_server_url.rstrip('/')}{prefix}"
            if not self.auth_server_external_url.endswith(prefix):
                self.auth_server_external_url = f"{self.auth_server_external_url.rstrip('/')}{prefix}"

        if self.registry_url.endswith("/"):
            self.registry_url = self.registry_url.rstrip("/")

        if self.registry_client_url.endswith("/"):
            self.registry_client_url = self.registry_client_url.rstrip("/")

    # ==================== Shared Properties ====================

    @cached_property
    def jwt_signing_config(self) -> JwtSigningConfig:
        return JwtSigningConfig(
            jwt_private_key=self.jwt_private_key,
            jwt_issuer=self.jwt_issuer,
            jwt_self_signed_kid=self.jwt_self_signed_kid,
            jwt_audience=self.jwt_audience,
            registry_app_name=self.registry_app_name,
        )

    @cached_property
    def jwt_token_config(self) -> JwtTokenConfig:
        return JwtTokenConfig(
            jwt_private_key=self.jwt_private_key,
            jwt_public_key=self.jwt_public_key,
            jwt_issuer=self.jwt_issuer,
            jwt_self_signed_kid=self.jwt_self_signed_kid,
            managed_agents_audience=self.jwt_audience_managed_agents,
            crud_services_audience=self.jwt_audience_crud_services,
            registry_client_id=self.registry_app_name,
            headless_agent_client_id=self.headless_agent_client_id,
            all_scopes=frozenset(self.scopes_list),
        )

    @cached_property
    def telemetry_config(self) -> TelemetryConfig:
        return TelemetryConfig(
            otel_metrics_config_path=self.otel_metrics_config_path,
            otel_exporter_otlp_endpoint=self.otel_exporter_otlp_endpoint,
            otel_prometheus_enabled=self.otel_prometheus_enabled,
            otel_prometheus_port=self.otel_prometheus_port,
            build_version=self.build_version,
            deployment_environment=self.deployment_environment,
            otel_gateway_token=self.otel_gateway_token,
            otel_trace_hide_inputs=self.otel_trace_hide_inputs,
            otel_trace_hide_outputs=self.otel_trace_hide_outputs,
            otel_trace_hide_llm_tools=self.otel_trace_hide_llm_tools,
            otel_trace_hide_llm_invocation_parameters=self.otel_trace_hide_llm_invocation_parameters,
        )

    @cached_property
    def scopes_config(self) -> dict[str, Any]:
        return load_scopes_config()

    @cached_property
    def scopes_list(self) -> list[str]:
        scopes: set[str] = set()

        for key in self.scopes_config:
            if key != "group_mappings":
                scopes.add(key)

        return list(scopes)

    @cached_property
    def jwt_issuer(self) -> str:
        """
        Per RFC 8414 requirement on issuer:
        - Both the "issuer" field of the response document of the well-known route(s) and the `iss`
          claim of the JWT tokens issued by our auth-server must be the URL that is the well-known
          URL with the well-known path portion stripped.
        - For example, our well-known routes are
          `https://jarvis-demo.ascendingdc.com/.well-known/openid-configuration`, and
          `https://jarvis-demo.ascendingdc.com/.well-known/oauth-authorization-server`. Therefore our
          "issuer" must be `https://jarvis-demo.ascendingdc.com`.
        """
        result = urlparse(self.auth_server_external_url)
        # `result.netloc` is `host:port` if `:port` exists and `host` otherwise.
        return f"{result.scheme}://{result.netloc}"

    @cached_property
    def service_base_path(self) -> str:
        """
        The path portion of `REGISTRY_URL`, with trailing "/" stripped.
        When both `REGISTRY_URL` and `REGISTRY_CLIENT_URL` exist,
        their path portion must match after stripping trailing "/".
        """
        result = urlparse(self.registry_url)

        return result.path.rstrip("/")

    @cached_property
    def registry_client_origin(self) -> str:
        """CORS-safe origin (scheme://host[:port], no path) derived from registry_client_url."""
        result = urlparse(self.registry_client_url)
        return f"{result.scheme}://{result.netloc}"

    @cached_property
    def registry_success_redirect(self) -> str:
        return self.registry_client_url

    @cached_property
    def registry_error_redirect(self) -> str:
        return f"{self.registry_client_url.rstrip('/')}/login"

    @cached_property
    def registry_redirect_uri(self) -> str:
        return f"{self.registry_url.rstrip('/')}/redirect"

    def configure_logging(self, package_name: str) -> None:
        """
        Configure logging for the service identified by `package_name` and for `registry_pkgs`.

        We set handlers on two named loggers only to avoid noise from the root logger.
        Call this once at application startup, e.g. `settings.configure_logging("registry")`.
        """
        numeric_level = getattr(logging, self.log_level.upper(), logging.INFO)
        logging.getLogger("uvicorn.access").addFilter(_strip_access_log_query)

        service_logger = logging.getLogger(package_name)
        service_logger.propagate = False
        service_logger.setLevel(numeric_level)

        if len(service_logger.handlers) == 0:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter(self.log_format))
            service_logger.addHandler(handler)

        registry_pkgs_logger = logging.getLogger("registry_pkgs")
        registry_pkgs_logger.propagate = False
        registry_pkgs_logger.setLevel(numeric_level)

        if len(registry_pkgs_logger.handlers) == 0:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter(self.log_format))
            registry_pkgs_logger.addHandler(handler)

"""JWT minting helpers for AWS Bedrock AgentCore Runtime access."""

from time import monotonic
from typing import Any
from urllib.parse import urlparse

from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.jwt_tokens import TOKEN_CLASS_CLAIM
from registry_pkgs.core.jwt_utils import build_jwt_payload, encode_jwt
from registry_pkgs.models.federation import AgentCoreRuntimeAccessConfig, AgentCoreRuntimeJwtConfig

_AGENTCORE_JWT_TTL_SECONDS = 3600
_AGENTCORE_JWT_LEEWAY_SECONDS = 60
_RESERVED_CUSTOM_CLAIMS = frozenset(
    {"iss", "aud", "sub", "iat", "exp", "nbf", "jti", "token_type", "client_id", "scope", TOKEN_CLASS_CLAIM}
)
_token_cache: dict[tuple[str, str, str, str], tuple[str, float]] = {}


def _normalize_claim_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return [_normalize_claim_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_claim_value(item) for item in value)
    if isinstance(value, dict):
        return {key: _normalize_claim_value(item) for key, item in value.items()}
    return value


def _issuer_from_discovery_url(discovery_url: str) -> str:
    parsed = urlparse(discovery_url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("runtimeAccess.jwt.discoveryUrl must include a scheme and host")
    return f"{parsed.scheme}://{parsed.netloc}"


def _build_agentcore_extra_claims(runtime_jwt_config: AgentCoreRuntimeJwtConfig) -> dict[str, Any]:
    extra_claims: dict[str, Any] = {}
    if runtime_jwt_config.allowedClients:
        extra_claims["client_id"] = _normalize_claim_value(runtime_jwt_config.allowedClients[0])
    if runtime_jwt_config.allowedScopes:
        cleaned_scopes = [
            scope for scope in (_normalize_claim_value(scope) for scope in runtime_jwt_config.allowedScopes) if scope
        ]
        if cleaned_scopes:
            extra_claims["scope"] = " ".join(cleaned_scopes)
    if runtime_jwt_config.customClaims:
        reserved = _RESERVED_CUSTOM_CLAIMS.intersection(runtime_jwt_config.customClaims)
        if reserved:
            raise ValueError(f"runtimeAccess.jwt.customClaims contains reserved claims: {', '.join(sorted(reserved))}")
        extra_claims.update(_normalize_claim_value(runtime_jwt_config.customClaims))
    return extra_claims


def mint_agentcore_runtime_jwt(
    runtime_jwt_config: AgentCoreRuntimeJwtConfig | None,
    *,
    subject: str,
    signing: JwtSigningConfig,
    expires_in_seconds: int,
) -> str:
    """Mint a self-signed JWT accepted by a specific AgentCore runtime."""
    issuer = signing.jwt_issuer
    audience = signing.jwt_audience
    extra_claims: dict[str, Any] = {}

    if runtime_jwt_config is not None:
        if runtime_jwt_config.discoveryUrl:
            issuer = _issuer_from_discovery_url(runtime_jwt_config.discoveryUrl)
        if runtime_jwt_config.audiences:
            audience = _normalize_claim_value(runtime_jwt_config.audiences[0])
        extra_claims = _build_agentcore_extra_claims(runtime_jwt_config)

    payload = build_jwt_payload(
        subject=subject,
        issuer=issuer,
        audience=audience,
        expires_in_seconds=expires_in_seconds,
        extra_claims=extra_claims or None,
    )
    return encode_jwt(payload, signing.jwt_private_key, kid=signing.jwt_self_signed_kid)


def parse_agentcore_runtime_access(
    runtime_access: AgentCoreRuntimeAccessConfig | dict[str, Any],
) -> AgentCoreRuntimeAccessConfig:
    """Return a validated runtime-access model from stored MCP/A2A config."""
    if isinstance(runtime_access, AgentCoreRuntimeAccessConfig):
        return runtime_access
    return AgentCoreRuntimeAccessConfig.model_validate(runtime_access)


def sign_agentcore_jwt(
    runtime_jwt_config: AgentCoreRuntimeJwtConfig | None,
    *,
    subject: str,
    signing: JwtSigningConfig,
    server_id: str,
) -> str:
    """Return a process-cached JWT without I/O for agno's synchronous header_provider."""
    key = (
        server_id,
        subject,
        runtime_jwt_config.model_dump_json() if runtime_jwt_config else "",
        signing.jwt_self_signed_kid,
    )
    now = monotonic()
    cached = _token_cache.get(key)
    if cached is not None and now < cached[1]:
        return cached[0]

    token = mint_agentcore_runtime_jwt(
        runtime_jwt_config,
        subject=subject,
        signing=signing,
        expires_in_seconds=_AGENTCORE_JWT_TTL_SECONDS,
    )
    expired_keys = [entry_key for entry_key, (_, expires_at) in _token_cache.items() if expires_at <= now]
    for expired_key in expired_keys:
        del _token_cache[expired_key]
    _token_cache[key] = (token, now + _AGENTCORE_JWT_TTL_SECONDS - _AGENTCORE_JWT_LEEWAY_SECONDS)
    return token

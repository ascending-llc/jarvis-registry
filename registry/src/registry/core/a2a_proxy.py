import re
from collections.abc import Generator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from registry_pkgs.core import a2a_http
from registry_pkgs.core.agentcore_jwt import mint_agentcore_runtime_jwt
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import guarded_a2a_transport, per_call_a2a_client
from registry_pkgs.federation.provider_endpoints import require_agentcore_runtime_url
from registry_pkgs.models.federation import AgentCoreRuntimeJwtConfig

_ClientCacheConfig = tuple[bool, AgentCoreRuntimeJwtConfig | None]
_HTTP_JSON_SEGMENT = re.compile(r"[A-Za-z0-9_~:-][A-Za-z0-9._~:-]*", re.ASCII)


class A2AProxyPathError(ValueError):
    """The caller-supplied HTTP+JSON path is not allowed."""


def _validate_http_json_path(subpath: str) -> None:
    """Validate each slash-delimited segment of a caller-supplied HTTP+JSON subpath."""
    for segment in subpath.split("/"):
        if not _HTTP_JSON_SEGMENT.fullmatch(segment):
            raise A2AProxyPathError("Invalid A2A HTTP+JSON path")


def build_http_json_target_url(base_url: str, subpath: str) -> str:
    """Join and confine an HTTP+JSON subpath under an agent's base URL.

    Any route that appends caller-supplied input to an agent URL must use this function.
    """
    _validate_http_json_path(subpath)

    base = a2a_http.URL(base_url)
    if base.query or base.fragment or "?" in base_url or "#" in base_url:
        raise A2AProxyPathError("Agent base URL must not contain a query string or fragment")

    target = a2a_http.URL(base_url.rstrip("/") + "/" + subpath)
    expected_prefix = base.raw_path.rstrip(b"/") + b"/"
    if (
        target.scheme != base.scheme
        or target.host != base.host
        or target.port != base.port
        or not target.raw_path.startswith(expected_prefix)
    ):
        raise A2AProxyPathError("Target URL escapes the agent base URL")

    return str(target)


class AuthServerJwtAuth(a2a_http.Auth):
    def __init__(
        self,
        *,
        jwt_signing_config: JwtSigningConfig,
        runtime_jwt_config: AgentCoreRuntimeJwtConfig | None,
        subject: str,
        expires_in_seconds: int,
    ) -> None:
        super().__init__()

        self._jwt_signing_config = jwt_signing_config
        self._runtime_jwt_config = runtime_jwt_config
        self._subject = subject
        self._ttl_seconds = expires_in_seconds
        self._leeway: int = 60  # Try to refresh JWT 1 min before expiration.

        self._jwt: str | None = None
        self._jwt_expires_at: datetime | None = None

    def _sign_jwt(self) -> None:
        self._jwt = mint_agentcore_runtime_jwt(
            self._runtime_jwt_config,
            subject=self._subject,
            signing=self._jwt_signing_config,
            expires_in_seconds=self._ttl_seconds,
        )

        self._jwt_expires_at = datetime.now(UTC) + timedelta(seconds=self._ttl_seconds - self._leeway)

    def auth_flow(self, request: a2a_http.Request) -> Generator[a2a_http.Request, a2a_http.Response, None]:
        require_agentcore_runtime_url(str(request.url))
        if self._jwt_expires_at is None or datetime.now(UTC) >= self._jwt_expires_at:
            self._sign_jwt()

        request.headers["Authorization"] = f"Bearer {self._jwt}"

        yield request


@dataclass(frozen=True)
class _AgentEntry:
    config: _ClientCacheConfig
    transport: a2a_http.AsyncBaseTransport
    auth: AuthServerJwtAuth | None


class A2AProxyClientRegistry:
    """Keep one pool and signing cache per agent. Each call gets its own cookie jar."""

    def __init__(
        self,
        *,
        jwt_signing_config: JwtSigningConfig,
        jwt_subject: str,
        jwt_expires_in_seconds: int = 3600,
        max_connections: int = 100,
        max_keepalive_connections: int = 20,
    ) -> None:
        self._jwt_signing_config = jwt_signing_config
        self._jwt_subject = jwt_subject
        self._expires_in_seconds = jwt_expires_in_seconds
        self._limits = a2a_http.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )

        self._entries: dict[str, _AgentEntry] = {}

    def _build_auth(
        self,
        *,
        agentcore_jwt: bool,
        runtime_jwt_config: AgentCoreRuntimeJwtConfig | None,
    ) -> AuthServerJwtAuth | None:
        if not agentcore_jwt:
            return None
        return AuthServerJwtAuth(
            jwt_signing_config=self._jwt_signing_config,
            runtime_jwt_config=runtime_jwt_config,
            subject=self._jwt_subject,
            expires_in_seconds=self._expires_in_seconds,
        )

    def get(
        self,
        agent_slug: str,
        *,
        agentcore_jwt: bool = False,
        runtime_jwt_config: AgentCoreRuntimeJwtConfig | None = None,
    ) -> a2a_http.AsyncClient:
        config = (agentcore_jwt, runtime_jwt_config)
        entry = self._entries.get(agent_slug)
        if entry is None or entry.config != config:
            auth = self._build_auth(agentcore_jwt=agentcore_jwt, runtime_jwt_config=runtime_jwt_config)
            transport = entry.transport if entry is not None else guarded_a2a_transport(limits=self._limits)
            entry = _AgentEntry(config=config, transport=transport, auth=auth)
            self._entries[agent_slug] = entry

        return per_call_a2a_client(entry.transport, auth=entry.auth, timeout=a2a_http.Timeout(30.0, read=60.0))

    async def close(self) -> None:
        entries, self._entries = self._entries, {}
        async with AsyncExitStack() as cleanup:
            for entry in reversed(entries.values()):
                cleanup.push_async_callback(entry.transport.aclose)

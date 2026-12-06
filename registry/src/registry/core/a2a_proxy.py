from datetime import UTC, datetime, timedelta

from registry_pkgs.core import a2a_http
from registry_pkgs.core.agentcore_jwt import mint_agentcore_runtime_jwt
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.federation.provider_endpoints import require_agentcore_runtime_url
from registry_pkgs.models.federation import AgentCoreRuntimeJwtConfig

_ClientCacheConfig = tuple[bool, AgentCoreRuntimeJwtConfig | None]


class AuthServerJwtAuth(a2a_http.Auth):
    def __init__(
        self,
        *,
        jwt_signing_config: JwtSigningConfig,
        runtime_jwt_config: AgentCoreRuntimeJwtConfig | None,
        subject: str,
        expires_in_seconds: int,
    ):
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

    def auth_flow(self, request):
        require_agentcore_runtime_url(str(request.url))
        if self._jwt_expires_at is None or datetime.now(UTC) >= self._jwt_expires_at:
            self._sign_jwt()

        request.headers["Authorization"] = f"Bearer {self._jwt}"

        yield request


class A2AProxyClientRegistry:
    def __init__(
        self,
        *,
        jwt_signing_config: JwtSigningConfig,
        jwt_subject: str,
        jwt_expires_in_seconds: int = 3600,
        max_connections: int = 100,
        max_keepalive_connections: int = 20,
    ):
        self._jwt_signing_config = jwt_signing_config
        self._jwt_subject = jwt_subject
        self._expires_in_seconds = jwt_expires_in_seconds
        self._limits = a2a_http.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )

        self._dict: dict[str, tuple[_ClientCacheConfig, a2a_http.AsyncClient]] = {}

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
        cache_config = (agentcore_jwt, runtime_jwt_config)
        cached = self._dict.get(agent_slug)
        if cached is not None:
            cached_config, cached_client = cached
            if cached_config == cache_config:
                return cached_client
            cached_client.auth = self._build_auth(  # type: ignore[assignment]
                agentcore_jwt=agentcore_jwt,
                runtime_jwt_config=runtime_jwt_config,
            )
            self._dict[agent_slug] = (cache_config, cached_client)
            return cached_client

        auth = self._build_auth(
            agentcore_jwt=agentcore_jwt,
            runtime_jwt_config=runtime_jwt_config,
        )

        client = a2a_http.AsyncClient(
            timeout=a2a_http.Timeout(30.0, read=60.0),
            follow_redirects=True,
            limits=self._limits,
            auth=auth,
        )

        self._dict[agent_slug] = (cache_config, client)

        return client

    async def close(self) -> None:
        clients = [client for _cache_config, client in self._dict.values()]

        self._dict.clear()

        for client in clients:
            await client.aclose()

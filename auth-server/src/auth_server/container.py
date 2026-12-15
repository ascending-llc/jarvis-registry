from functools import cache, cached_property

from itsdangerous import URLSafeTimedSerializer
from redis.asyncio import Redis

from registry_pkgs.core.consent_store import ConsentStore, PendingConsentStore
from registry_pkgs.core.oauth_state_store import OAuthStateStore
from registry_pkgs.directory import (
    GroupService,
    IdPGroupDirectoryClient,
    UserAuthorizationResolver,
    build_directory_clients,
    close_directory_clients,
    sync_enabled_clients,
)
from registry_pkgs.google.cloud_identity_client import CloudIdentityGroupsClient
from registry_pkgs.models import ExtendedGroupSource
from registry_pkgs.oauth.identity import IdentityService

from .core.config import AuthSettings
from .core.types import AllowedProvider
from .providers.factory import get_auth_provider
from .services.client_registration_service import ClientRegistrationService
from .services.server_service import ServerService
from .services.token_grant_service import TokenGrantService
from .utils.config_loader import AuthProviderConfig, EntraConfig, OAuth2Config, OAuth2ConfigLoader


class AuthContainer:
    """App-scoped dependencies for the auth server."""

    def __init__(self, settings: AuthSettings, *, redis_client: Redis) -> None:
        self._settings = settings
        self.redis_client = redis_client
        # Eagerly load OAuth2 config so app can fail early and loudly on start-up if config file is off.
        self._config_loader = OAuth2ConfigLoader(self._settings)
        self._oauth2_config = self._config_loader.get_config()

    @property
    def oauth2_config(self) -> OAuth2Config:
        return self._oauth2_config

    @cached_property
    def server_service(self) -> ServerService:
        return ServerService()

    @cached_property
    def identity_service(self) -> IdentityService:
        return IdentityService()

    @cached_property
    def signer(self) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(self._settings.secret_key)

    @cached_property
    def oauth_state_store(self) -> OAuthStateStore:
        return OAuthStateStore(
            redis_client=self.redis_client,
            key_prefix=self._settings.auth_server_redis_key_prefix,
            client_secret_hash_key=self._settings.secret_key,
        )

    @cached_property
    def consent_store(self) -> ConsentStore:
        return ConsentStore(redis_client=self.redis_client, key_prefix=self._settings.auth_server_redis_key_prefix)

    @cached_property
    def pending_consent_store(self) -> PendingConsentStore:
        return PendingConsentStore(
            redis_client=self.redis_client,
            key_prefix=self._settings.auth_server_redis_key_prefix,
        )

    @cached_property
    def client_registration_service(self) -> ClientRegistrationService:
        return ClientRegistrationService(self.oauth_state_store)

    @cached_property
    def directory_clients(self) -> dict[ExtendedGroupSource, IdPGroupDirectoryClient]:
        return build_directory_clients(self._settings, self.cloud_identity_client)

    @cached_property
    def group_service(self) -> GroupService:
        return GroupService(directory_clients=sync_enabled_clients(self._settings, self.directory_clients))

    @cached_property
    def authorization_resolver(self) -> UserAuthorizationResolver:
        return UserAuthorizationResolver(
            settings=self._settings,
            clients=self.directory_clients,
            group_service=self.group_service,
        )

    @cached_property
    def token_grant_service(self) -> TokenGrantService:
        return TokenGrantService(self.oauth_state_store, self.consent_store, self.authorization_resolver)

    @cached_property
    def cloud_identity_client(self) -> CloudIdentityGroupsClient:
        return CloudIdentityGroupsClient(
            self._settings.google_service_account_key_json, customer_id=self._settings.google_customer_id
        )

    @cache
    def get_provider_config(self, provider: AllowedProvider) -> AuthProviderConfig | EntraConfig:
        return self._config_loader.get_provider_config(provider)

    @cache
    def get_auth_provider(self, provider: AllowedProvider):
        return get_auth_provider(
            provider,
            self._oauth2_config,
            self.cloud_identity_client,
            self._settings,
        )

    async def aclose(self) -> None:
        """Close outbound HTTP clients held by this container."""
        try:
            await close_directory_clients(self.directory_clients)
        finally:
            await self.cloud_identity_client.aclose()

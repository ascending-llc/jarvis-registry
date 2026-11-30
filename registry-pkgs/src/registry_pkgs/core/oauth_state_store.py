"""Redis-backed OAuth state storage shared by registry and auth-server."""

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

CLIENT_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 600
REFRESH_TOKEN_TTL_SECONDS = 14 * 24 * 3600

_GET_AND_DELETE_SCRIPT = """
local val = redis.call('GET', KEYS[1])
if not val then return nil end
redis.call('DEL', KEYS[1])
return val
"""

_GET_AND_EXTEND_TTL_SCRIPT = """
local val = redis.call('GET', KEYS[1])
if not val then return nil end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return val
"""

_ROTATE_REFRESH_TOKEN_SCRIPT = """
local old_key = KEYS[1]
local new_key = KEYS[2]
local ttl = tonumber(ARGV[1])
local new_val = ARGV[2]

local val = redis.call('GET', old_key)
if not val then return nil end

redis.call('DEL', old_key)
redis.call('SET', new_key, new_val, 'EX', ttl)
return val
"""

_ISSUE_DEVICE_REFRESH_TOKEN_SCRIPT = """
local device_key = KEYS[1]
local refresh_key = KEYS[2]
local expected_client_id = ARGV[1]
local expected_user_id = ARGV[2]
local expected_server_path = ARGV[3]
local refresh_ttl = tonumber(ARGV[4])
local refresh_data = ARGV[5]

local raw_device = redis.call('GET', device_key)
if not raw_device then return nil end

local device_data = cjson.decode(raw_device)
if device_data['status'] ~= 'approved'
    or device_data['client_id'] ~= expected_client_id
    or device_data['user_id'] ~= expected_user_id
    or device_data['server_path'] ~= expected_server_path then
    return nil
end

redis.call('SET', refresh_key, refresh_data, 'EX', refresh_ttl)
redis.call('DEL', device_key)
return raw_device
"""


class OAuthClientReader(Protocol):
    async def get_client(self, client_id: str) -> dict[str, Any] | None: ...

    async def validate_client_credentials(
        self,
        client_id: str,
        client_secret: str | None = None,
    ) -> bool: ...


class OAuthClientStoreProtocol(OAuthClientReader, Protocol):
    async def save_client(self, client_id: str, metadata: dict[str, Any]) -> None: ...

    async def list_clients(self) -> list[dict[str, Any]]: ...


class AuthCodeStore(Protocol):
    async def save_authcode(self, code: str, data: dict[str, Any]) -> None: ...

    async def get_authcode(self, code: str) -> dict[str, Any] | None: ...

    async def consume_authcode(self, code: str) -> dict[str, Any] | None: ...


class RefreshTokenStore(Protocol):
    async def save_refresh_token(self, token: str, data: dict[str, Any]) -> None: ...

    async def get_refresh_token(self, token: str) -> dict[str, Any] | None: ...

    async def rotate_refresh_token(
        self,
        old_token: str,
        new_token: str,
        new_data: dict[str, Any],
    ) -> dict[str, Any] | None: ...


class DeviceCodeStore(Protocol):
    async def save_device_authorization(
        self,
        device_code: str,
        user_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None: ...

    async def save_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None: ...

    async def get_device_code(self, device_code: str) -> dict[str, Any] | None: ...

    async def update_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
    ) -> bool: ...

    async def save_user_code(
        self,
        user_code: str,
        device_code: str,
        ttl_seconds: int,
    ) -> None: ...

    async def get_user_code(self, user_code: str) -> str | None: ...

    async def delete_user_code(self, user_code: str) -> None: ...

    async def consume_device_code(self, device_code: str) -> dict[str, Any] | None: ...

    async def consume_device_code_and_save_refresh_token(
        self,
        device_code: str,
        refresh_token: str,
        refresh_data: dict[str, Any],
        *,
        expected_client_id: str,
        expected_user_id: str,
        expected_server_path: str,
    ) -> dict[str, Any] | None: ...


class DownstreamOAuthStoreProtocol(OAuthClientReader, RefreshTokenStore, DeviceCodeStore, Protocol):
    """Narrow store surface required by registry's per-server downstream OAuth flow."""


class OAuthStateStoreProtocol(
    OAuthClientStoreProtocol,
    AuthCodeStore,
    RefreshTokenStore,
    DeviceCodeStore,
    Protocol,
):
    """Full OAuth state surface used by auth-server."""


def _decode_redis_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


class _RedisJsonStore:
    """Small Redis JSON helper shared by client and OAuth state stores."""

    def __init__(self, redis_client: Redis) -> None:
        self._redis = redis_client

    async def set_json(
        self,
        key: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        try:
            await self._redis.set(key, self.dumps_json(data), ex=ttl_seconds)
        except RedisError:
            logger.exception("Failed to save OAuth state to Redis key=%s", key)
            raise

    async def get_json(self, key: str) -> dict[str, Any] | None:
        try:
            return self.loads_json(await self._redis.get(key))
        except RedisError:
            logger.exception("Failed to get OAuth state from Redis key=%s", key)
            raise

    async def get_json_without_ttl_slide(self, key: str | bytes) -> dict[str, Any] | None:
        redis_key = _decode_redis_value(key)
        if redis_key is None:
            return None
        return await self.get_json(redis_key)

    def dumps_json(self, data: dict[str, Any]) -> str:
        return json.dumps(data, separators=(",", ":"))

    def loads_json(self, raw_data: Any) -> dict[str, Any] | None:
        decoded = _decode_redis_value(raw_data)
        if decoded is None:
            return None
        loaded = json.loads(decoded)
        if not isinstance(loaded, dict):
            raise TypeError("OAuth Redis state payload must be a JSON object")
        return loaded


class OAuthClientStore:
    """Persist DCR client metadata in Redis behind a narrow client-store facade.

    Client listing scans Redis keys and is intended for admin/debug use only.
    Do not call it from request hot paths.
    """

    def __init__(
        self,
        redis_client: Redis,
        key_prefix: str,
        client_secret_hash_key: str,
    ) -> None:
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._client_secret_hash_key = client_secret_hash_key
        self._json_store = _RedisJsonStore(redis_client)

    async def save_client(self, client_id: str, metadata: dict[str, Any]) -> None:
        stored_metadata = self._prepare_client_metadata(metadata)
        await self._json_store.set_json(self._client_key(client_id), stored_metadata, CLIENT_TTL_SECONDS)

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        key = self._client_key(client_id)
        try:
            raw = await self._redis.eval(_GET_AND_EXTEND_TTL_SCRIPT, 1, key, CLIENT_TTL_SECONDS)
        except RedisError:
            logger.exception("Failed to get/extend OAuth client TTL for client_id=%s", client_id)
            raise
        return self._json_store.loads_json(raw)

    async def get_clients_without_ttl_slide(self, client_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        if not client_ids:
            return {}
        values = await self._redis.mget([self._client_key(client_id) for client_id in client_ids])
        return {
            client_id: self._json_store.loads_json(value) for client_id, value in zip(client_ids, values, strict=True)
        }

    async def validate_client_credentials(
        self,
        client_id: str,
        client_secret: str | None = None,
    ) -> bool:
        client_metadata = await self.get_client(client_id)
        if client_metadata is None:
            return False

        if client_metadata.get("token_endpoint_auth_method") != "client_secret_post":
            return True

        expected_hash = client_metadata.get("client_secret_hash")
        if not isinstance(expected_hash, str) or client_secret is None:
            return False

        provided_hash = self._hash_client_secret(client_secret)
        return hmac.compare_digest(expected_hash, provided_hash)

    async def list_clients(self) -> list[dict[str, Any]]:
        try:
            clients = []
            async for key in self._redis.scan_iter(match=self._client_key("*"), count=100):
                client_metadata = await self._json_store.get_json_without_ttl_slide(key)
                if client_metadata is None:
                    continue
                clients.append(
                    {
                        "client_id": client_metadata.get("client_id"),
                        "client_name": client_metadata.get("client_name"),
                        "grant_types": client_metadata.get("grant_types"),
                        "registered_at": client_metadata.get("registered_at"),
                        "ip_address": client_metadata.get("ip_address"),
                    }
                )
            return clients
        except RedisError:
            logger.exception("Failed to list OAuth clients from Redis")
            return []

    def _client_key(self, client_id: str) -> str:
        return f"{self._key_prefix}:oauth:client:{client_id}"

    def _prepare_client_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        stored_metadata = dict(metadata)
        client_secret = stored_metadata.pop("client_secret", None)

        if isinstance(client_secret, str):
            stored_metadata["client_secret_hash"] = self._hash_client_secret(client_secret)

        return stored_metadata

    def _hash_client_secret(self, client_secret: str) -> str:
        return hmac.new(
            self._client_secret_hash_key.encode("utf-8"),
            client_secret.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()


class OAuthStateStore:
    """Persist full OAuth flow state in Redis.

    Client metadata is delegated to ``OAuthClientStore`` so registry can depend on a narrow client
    facade while auth-server keeps its full state-store API.
    """

    def __init__(
        self,
        redis_client: Redis,
        key_prefix: str,
        client_secret_hash_key: str,
    ) -> None:
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._json_store = _RedisJsonStore(redis_client)
        self._client_store = OAuthClientStore(
            redis_client=redis_client,
            key_prefix=key_prefix,
            client_secret_hash_key=client_secret_hash_key,
        )

    async def save_client(self, client_id: str, metadata: dict[str, Any]) -> None:
        await self._client_store.save_client(client_id, metadata)

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        return await self._client_store.get_client(client_id)

    async def validate_client_credentials(
        self,
        client_id: str,
        client_secret: str | None = None,
    ) -> bool:
        return await self._client_store.validate_client_credentials(client_id, client_secret)

    async def list_clients(self) -> list[dict[str, Any]]:
        return await self._client_store.list_clients()

    async def save_authcode(self, code: str, data: dict[str, Any]) -> None:
        await self._json_store.set_json(self._authcode_key(code), data, AUTH_CODE_TTL_SECONDS)

    async def get_authcode(self, code: str) -> dict[str, Any] | None:
        return await self._json_store.get_json(self._authcode_key(code))

    async def consume_authcode(self, code: str) -> dict[str, Any] | None:
        try:
            raw_data = await self._redis.eval(_GET_AND_DELETE_SCRIPT, 1, self._authcode_key(code))
        except RedisError:
            logger.exception("Failed to consume OAuth authorization code")
            raise

        return self._json_store.loads_json(raw_data)

    async def save_refresh_token(self, token: str, data: dict[str, Any]) -> None:
        stored_data = dict(data)
        stored_data.setdefault("expires_at", int(time.time()) + REFRESH_TOKEN_TTL_SECONDS)
        await self._json_store.set_json(self._refresh_key(token), stored_data, REFRESH_TOKEN_TTL_SECONDS)

    async def get_refresh_token(self, token: str) -> dict[str, Any] | None:
        return await self._json_store.get_json(self._refresh_key(token))

    async def rotate_refresh_token(
        self,
        old_token: str,
        new_token: str,
        new_data: dict[str, Any],
    ) -> dict[str, Any] | None:
        try:
            raw_old_data = await self._redis.eval(
                _ROTATE_REFRESH_TOKEN_SCRIPT,
                2,
                self._refresh_key(old_token),
                self._refresh_key(new_token),
                REFRESH_TOKEN_TTL_SECONDS,
                self._json_store.dumps_json(new_data),
            )
        except RedisError:
            logger.exception("Failed to rotate OAuth refresh token")
            raise

        return self._json_store.loads_json(raw_old_data)

    async def save_device_authorization(
        self,
        device_code: str,
        user_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.set(self._device_key(device_code), self._json_store.dumps_json(data), ex=ttl_seconds)
                pipe.set(self._user_code_key(user_code), device_code, ex=ttl_seconds)
                await pipe.execute()
        except RedisError:
            logger.exception("Failed to save OAuth device authorization state")
            raise

    async def save_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        await self._json_store.set_json(self._device_key(device_code), data, ttl_seconds)

    async def get_device_code(self, device_code: str) -> dict[str, Any] | None:
        return await self._json_store.get_json(self._device_key(device_code))

    async def update_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
    ) -> bool:
        key = self._device_key(device_code)

        try:
            remaining_ttl = await self._redis.ttl(key)
            if remaining_ttl <= 0:
                if remaining_ttl == -1:
                    logger.warning("OAuth device code key exists without TTL: %s", key)
                return False

            return bool(await self._redis.set(key, self._json_store.dumps_json(data), xx=True, keepttl=True))
        except RedisError:
            logger.exception("Failed to update OAuth device code")
            raise

    async def save_user_code(
        self,
        user_code: str,
        device_code: str,
        ttl_seconds: int,
    ) -> None:
        try:
            await self._redis.set(self._user_code_key(user_code), device_code, ex=ttl_seconds)
        except RedisError:
            logger.exception("Failed to save OAuth user code")
            raise

    async def get_user_code(self, user_code: str) -> str | None:
        try:
            return _decode_redis_value(await self._redis.get(self._user_code_key(user_code)))
        except RedisError:
            logger.exception("Failed to get OAuth user code")
            raise

    async def delete_user_code(self, user_code: str) -> None:
        try:
            await self._redis.delete(self._user_code_key(user_code))
        except RedisError:
            logger.exception("Failed to delete OAuth user code")
            raise

    async def consume_device_code(self, device_code: str) -> dict[str, Any] | None:
        try:
            raw_data = await self._redis.eval(_GET_AND_DELETE_SCRIPT, 1, self._device_key(device_code))
        except RedisError:
            logger.exception("Failed to consume OAuth device code")
            raise

        return self._json_store.loads_json(raw_data)

    async def consume_device_code_and_save_refresh_token(
        self,
        device_code: str,
        refresh_token: str,
        refresh_data: dict[str, Any],
        *,
        expected_client_id: str,
        expected_user_id: str,
        expected_server_path: str,
    ) -> dict[str, Any] | None:
        stored_refresh_data = dict(refresh_data)
        stored_refresh_data.setdefault("expires_at", int(time.time()) + REFRESH_TOKEN_TTL_SECONDS)
        try:
            raw_data = await self._redis.eval(
                _ISSUE_DEVICE_REFRESH_TOKEN_SCRIPT,
                2,
                self._device_key(device_code),
                self._refresh_key(refresh_token),
                expected_client_id,
                expected_user_id,
                expected_server_path,
                REFRESH_TOKEN_TTL_SECONDS,
                self._json_store.dumps_json(stored_refresh_data),
            )
        except RedisError:
            logger.exception("Failed to atomically issue a refresh token from a device code")
            raise

        return self._json_store.loads_json(raw_data)

    def _authcode_key(self, code: str) -> str:
        return self._key("authcode", code)

    def _refresh_key(self, token: str) -> str:
        return self._key("refresh", token)

    def _device_key(self, device_code: str) -> str:
        return self._key("device", device_code)

    def _user_code_key(self, user_code: str) -> str:
        return self._key("user_code", user_code)

    def _key(self, state_type: str, state_id: str) -> str:
        return f"{self._key_prefix}:oauth:{state_type}:{state_id}"


class DownstreamOAuthStateStore:
    """Compose registry's downstream OAuth store from narrow state-store facets."""

    def __init__(
        self,
        client_store: OAuthClientReader,
        refresh_token_store: RefreshTokenStore,
        device_store: DeviceCodeStore,
    ) -> None:
        self._client_store = client_store
        self._refresh_token_store = refresh_token_store
        self._device_store = device_store

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        return await self._client_store.get_client(client_id)

    async def validate_client_credentials(
        self,
        client_id: str,
        client_secret: str | None = None,
    ) -> bool:
        return await self._client_store.validate_client_credentials(client_id, client_secret)

    async def save_refresh_token(self, token: str, data: dict[str, Any]) -> None:
        await self._refresh_token_store.save_refresh_token(token, data)

    async def get_refresh_token(self, token: str) -> dict[str, Any] | None:
        return await self._refresh_token_store.get_refresh_token(token)

    async def rotate_refresh_token(
        self,
        old_token: str,
        new_token: str,
        new_data: dict[str, Any],
    ) -> dict[str, Any] | None:
        return await self._refresh_token_store.rotate_refresh_token(old_token, new_token, new_data)

    async def save_device_authorization(
        self,
        device_code: str,
        user_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        await self._device_store.save_device_authorization(device_code, user_code, data, ttl_seconds)

    async def save_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        await self._device_store.save_device_code(device_code, data, ttl_seconds)

    async def get_device_code(self, device_code: str) -> dict[str, Any] | None:
        return await self._device_store.get_device_code(device_code)

    async def update_device_code(
        self,
        device_code: str,
        data: dict[str, Any],
    ) -> bool:
        return await self._device_store.update_device_code(device_code, data)

    async def save_user_code(
        self,
        user_code: str,
        device_code: str,
        ttl_seconds: int,
    ) -> None:
        await self._device_store.save_user_code(user_code, device_code, ttl_seconds)

    async def get_user_code(self, user_code: str) -> str | None:
        return await self._device_store.get_user_code(user_code)

    async def delete_user_code(self, user_code: str) -> None:
        await self._device_store.delete_user_code(user_code)

    async def consume_device_code(self, device_code: str) -> dict[str, Any] | None:
        return await self._device_store.consume_device_code(device_code)

    async def consume_device_code_and_save_refresh_token(
        self,
        device_code: str,
        refresh_token: str,
        refresh_data: dict[str, Any],
        *,
        expected_client_id: str,
        expected_user_id: str,
        expected_server_path: str,
    ) -> dict[str, Any] | None:
        return await self._device_store.consume_device_code_and_save_refresh_token(
            device_code,
            refresh_token,
            refresh_data,
            expected_client_id=expected_client_id,
            expected_user_id=expected_user_id,
            expected_server_path=expected_server_path,
        )

"""Unit tests for Redis-backed OAuth state storage."""

import json
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis

from registry_pkgs.core.oauth_state_store import (
    AUTH_CODE_TTL_SECONDS,
    CLIENT_TTL_SECONDS,
    REFRESH_TOKEN_TTL_SECONDS,
    DownstreamOAuthStateStore,
    OAuthClientStore,
    OAuthStateStore,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[FakeAsyncRedis]:
    async with FakeAsyncRedis(decode_responses=True) as client:
        yield client


@pytest.fixture
def store(redis_client: FakeAsyncRedis) -> OAuthStateStore:
    return OAuthStateStore(
        redis_client=redis_client,
        key_prefix="jarvis-auth-server-test",
        client_secret_hash_key="hash-key",
    )


async def test_save_and_get_client_hashes_secret_and_slides_ttl(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_client(
        "client-1",
        {
            "client_id": "client-1",
            "client_secret": "secret-value",
            "token_endpoint_auth_method": "client_secret_post",
            "client_name": "Test Client",
        },
    )

    key = "jarvis-auth-server-test:oauth:client:client-1"
    stored = json.loads(await redis_client.get(key))

    assert stored["client_id"] == "client-1"
    assert "client_secret" not in stored
    assert stored["client_secret_hash"] != "secret-value"

    await redis_client.expire(key, 100)
    assert await store.get_client("client-1") == stored
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(key) <= CLIENT_TTL_SECONDS


async def test_validate_client_credentials_uses_hash(
    store: OAuthStateStore,
) -> None:
    await store.save_client(
        "client-1",
        {
            "client_id": "client-1",
            "client_secret": "secret-value",
            "token_endpoint_auth_method": "client_secret_post",
        },
    )

    assert await store.validate_client_credentials("client-1", "secret-value") is True
    assert await store.validate_client_credentials("client-1", "wrong-secret") is False


async def test_validate_public_client_without_secret(
    store: OAuthStateStore,
) -> None:
    await store.save_client(
        "client-1",
        {
            "client_id": "client-1",
            "token_endpoint_auth_method": "none",
        },
    )

    assert await store.validate_client_credentials("client-1") is True


async def test_list_clients_excludes_secret_hash(
    store: OAuthStateStore,
) -> None:
    await store.save_client(
        "client-1",
        {
            "client_id": "client-1",
            "client_secret": "secret-value",
            "token_endpoint_auth_method": "client_secret_post",
            "client_name": "Test Client",
            "grant_types": ["authorization_code"],
            "registered_at": 123,
            "ip_address": "127.0.0.1",
        },
    )

    assert await store.list_clients() == [
        {
            "client_id": "client-1",
            "client_name": "Test Client",
            "grant_types": ["authorization_code"],
            "registered_at": 123,
            "ip_address": "127.0.0.1",
        }
    ]


async def test_consume_authcode_is_single_use(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_authcode("code-1", {"client_id": "client-1"})

    assert (
        AUTH_CODE_TTL_SECONDS - 1
        <= await redis_client.ttl("jarvis-auth-server-test:oauth:authcode:code-1")
        <= AUTH_CODE_TTL_SECONDS
    )
    assert await store.get_authcode("code-1") == {"client_id": "client-1"}
    assert await store.consume_authcode("code-1") == {"client_id": "client-1"}
    assert await store.consume_authcode("code-1") is None


async def test_rotate_refresh_token_consumes_old_token_and_creates_new_token(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_refresh_token(
        "old-token",
        {
            "client_id": "client-1",
            "user_info": {"username": "user-1"},
            "scope": "servers-read",
            "expires_at": 100,
        },
    )

    assert await store.get_refresh_token("old-token") == {
        "client_id": "client-1",
        "user_info": {"username": "user-1"},
        "scope": "servers-read",
        "expires_at": 100,
    }

    new_token_data = {
        "client_id": "client-1",
        "user_info": {"username": "user-1"},
        "scope": "servers-read",
        "expires_at": 200,
    }
    old_data = await store.rotate_refresh_token("old-token", "new-token", new_data=new_token_data)

    assert old_data == {
        "client_id": "client-1",
        "user_info": {"username": "user-1"},
        "scope": "servers-read",
        "expires_at": 100,
    }
    assert not await redis_client.exists("jarvis-auth-server-test:oauth:refresh:old-token")

    new_key = "jarvis-auth-server-test:oauth:refresh:new-token"
    new_data = json.loads(await redis_client.get(new_key))
    assert new_data["client_id"] == "client-1"
    assert new_data["user_info"] == {"username": "user-1"}
    assert new_data["scope"] == "servers-read"
    assert new_data["expires_at"] == 200
    assert REFRESH_TOKEN_TTL_SECONDS - 1 <= await redis_client.ttl(new_key) <= REFRESH_TOKEN_TTL_SECONDS
    assert await store.rotate_refresh_token("old-token", "another-token", new_data=new_token_data) is None
    assert await store.get_refresh_token("another-token") is None


async def test_rotate_refresh_token_preserves_json_array_shapes(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_refresh_token(
        "old-token",
        {
            "client_id": "client-1",
            "user_info": {"username": "user-1", "groups": []},
            "scope": "servers-read",
        },
    )

    await store.rotate_refresh_token(
        "old-token",
        "new-token",
        new_data={"client_id": "client-1", "user_info": {"username": "user-1", "groups": []}, "scope": "servers-read"},
    )

    new_key = "jarvis-auth-server-test:oauth:refresh:new-token"
    new_data = json.loads(await redis_client.get(new_key))
    assert new_data["user_info"]["groups"] == []


async def test_save_device_authorization_writes_device_and_user_code_in_transaction(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    with patch.object(redis_client, "pipeline", wraps=redis_client.pipeline) as pipeline:
        await store.save_device_authorization(
            device_code="device-1",
            user_code="USER-1234",
            data={"status": "pending"},
            ttl_seconds=600,
        )

    device_key = "jarvis-auth-server-test:oauth:device:device-1"
    user_code_key = "jarvis-auth-server-test:oauth:user_code:USER-1234"

    pipeline.assert_called_once_with(transaction=True)
    assert json.loads(await redis_client.get(device_key)) == {"status": "pending"}
    assert await redis_client.get(user_code_key) == "device-1"
    assert 599 <= await redis_client.ttl(device_key) <= 600
    assert 599 <= await redis_client.ttl(user_code_key) <= 600


async def test_get_update_and_delete_device_state(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_device_code("device-1", {"status": "pending"}, 600)
    key = "jarvis-auth-server-test:oauth:device:device-1"
    await redis_client.pexpire(key, 600_250)
    expires_at = await redis_client.pexpiretime(key)

    assert await store.get_device_code("device-1") == {"status": "pending"}
    assert await store.update_device_code("device-1", {"status": "approved"}) is True
    assert await store.get_device_code("device-1") == {"status": "approved"}
    assert await redis_client.pexpiretime(key) == expires_at

    await store.save_user_code("USER-1234", "device-1", 600)
    assert await store.get_user_code("USER-1234") == "device-1"
    await store.delete_user_code("USER-1234")
    assert await store.get_user_code("USER-1234") is None


async def test_update_device_code_skips_code_removed_after_ttl_read(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await store.save_device_code("device-1", {"status": "pending"}, 600)
    read_ttl = redis_client.ttl

    async def ttl_then_delete(key: str) -> int:
        remaining = await read_ttl(key)
        await redis_client.delete(key)
        return remaining

    monkeypatch.setattr(redis_client, "ttl", ttl_then_delete)
    assert await store.update_device_code("device-1", {"status": "approved"}) is False
    assert await store.get_device_code("device-1") is None


async def test_consume_device_code_is_single_use(store: OAuthStateStore) -> None:
    await store.save_device_code("device-1", {"status": "approved"}, 600)

    assert await store.consume_device_code("device-1") == {"status": "approved"}
    assert await store.consume_device_code("device-1") is None
    assert await store.get_device_code("device-1") is None


async def test_atomically_consumes_approved_device_and_saves_refresh_token(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
) -> None:
    await store.save_device_code(
        "device-1",
        {
            "status": "approved",
            "client_id": "client-1",
            "user_id": "user-1",
            "server_path": "github",
        },
        600,
    )

    consumed = await store.consume_device_code_and_save_refresh_token(
        "device-1",
        "refresh-1",
        {"client_id": "client-1", "user_id": "user-1", "server_path": "github"},
        expected_client_id="client-1",
        expected_user_id="user-1",
        expected_server_path="github",
    )

    assert consumed is not None
    assert consumed["status"] == "approved"
    assert await store.get_device_code("device-1") is None
    refresh_data = await store.get_refresh_token("refresh-1")
    assert refresh_data is not None
    assert refresh_data["client_id"] == "client-1"
    assert "expires_at" in refresh_data
    assert (
        REFRESH_TOKEN_TTL_SECONDS - 1
        <= await redis_client.ttl("jarvis-auth-server-test:oauth:refresh:refresh-1")
        <= REFRESH_TOKEN_TTL_SECONDS
    )


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("status", "denied"),
        ("client_id", "another-client"),
        ("user_id", "another-user"),
        ("server_path", "another-server"),
    ],
)
async def test_atomic_device_issue_preserves_code_when_binding_changed(
    store: OAuthStateStore, field: str, changed: str
) -> None:
    device = {"status": "approved", "client_id": "client-1", "user_id": "user-1", "server_path": "github"}
    device[field] = changed
    await store.save_device_code("device-1", device, 600)

    consumed = await store.consume_device_code_and_save_refresh_token(
        "device-1",
        "refresh-1",
        {"client_id": "client-1", "user_id": "user-1", "server_path": "github"},
        expected_client_id="client-1",
        expected_user_id="user-1",
        expected_server_path="github",
    )

    assert consumed is None
    assert await store.get_device_code("device-1") == device
    assert await store.get_refresh_token("refresh-1") is None


@pytest.mark.parametrize("ttl_value", [-2, -1, 0])
async def test_update_device_code_returns_false_when_ttl_is_not_positive(
    store: OAuthStateStore,
    redis_client: FakeAsyncRedis,
    ttl_value: int,
) -> None:
    key = "jarvis-auth-server-test:oauth:device:device-1"
    with patch("time.time", return_value=1_800_000_000):
        if ttl_value == -1:
            await redis_client.set(key, "pending")
        elif ttl_value == 0:
            await redis_client.set(key, "pending", px=250)
        assert await redis_client.ttl(key) == ttl_value
        assert await store.update_device_code("device-1", {"status": "approved"}) is False
        assert await redis_client.get(key) == (None if ttl_value == -2 else "pending")


async def test_oauth_state_store_keeps_all_state_under_one_prefix(redis_client: FakeAsyncRedis) -> None:
    store = OAuthStateStore(
        redis_client=redis_client,
        key_prefix="jarvis-auth-server",
        client_secret_hash_key="hash-key",
    )

    await store.save_client("client-1", {"client_id": "client-1", "token_endpoint_auth_method": "none"})
    await store.save_refresh_token("rt-1", {"client_id": "client-1", "user_id": "u1"})
    await store.save_authcode("code-1", {"client_id": "client-1"})

    assert await redis_client.exists("jarvis-auth-server:oauth:client:client-1")
    assert await redis_client.exists("jarvis-auth-server:oauth:refresh:rt-1")
    assert await redis_client.exists("jarvis-auth-server:oauth:authcode:code-1")


async def test_oauth_client_store_is_explicit_client_facade(redis_client: FakeAsyncRedis) -> None:
    client_store = OAuthClientStore(
        redis_client=redis_client,
        key_prefix="jarvis-auth-server",
        client_secret_hash_key="hash-key",
    )

    await client_store.save_client("client-1", {"client_id": "client-1", "token_endpoint_auth_method": "none"})

    assert await client_store.get_client("client-1") == {"client_id": "client-1", "token_endpoint_auth_method": "none"}
    assert await redis_client.exists("jarvis-auth-server:oauth:client:client-1")


async def test_batch_client_lookup_reads_metadata_without_renewing_registration(redis_client: FakeAsyncRedis) -> None:
    store = OAuthClientStore(redis_client, key_prefix="test", client_secret_hash_key="hash-key")
    key = "test:oauth:client:dcr-1"
    metadata = {"client_name": "Demo"}
    await store.save_client("dcr-1", metadata)
    await redis_client.pexpire(key, 100_250)
    expires_at = await redis_client.pexpiretime(key)

    with patch.object(redis_client, "mget", wraps=redis_client.mget) as mget:
        assert await store.get_clients_without_ttl_slide([]) == {}
        assert await store.get_clients_without_ttl_slide(["missing", "dcr-1"]) == {"missing": None, "dcr-1": metadata}
    mget.assert_called_once_with(["test:oauth:client:missing", key])
    assert await redis_client.pexpiretime(key) == expires_at


async def test_downstream_oauth_state_store_composes_client_and_refresh_stores(redis_client: FakeAsyncRedis) -> None:
    client_store = OAuthClientStore(
        redis_client=redis_client,
        key_prefix="jarvis-auth-server",
        client_secret_hash_key="hash-key",
    )
    refresh_store = OAuthStateStore(
        redis_client=redis_client,
        key_prefix="jarvis-registry",
        client_secret_hash_key="hash-key",
    )
    downstream_store = DownstreamOAuthStateStore(
        client_store=client_store,
        refresh_token_store=refresh_store,
        device_store=refresh_store,
    )

    await client_store.save_client("client-1", {"client_id": "client-1", "token_endpoint_auth_method": "none"})
    await downstream_store.save_refresh_token("rt-1", {"client_id": "client-1", "user_id": "u1"})
    await downstream_store.save_device_authorization(
        "device-1",
        "ABCD-EFGH",
        {"client_id": "client-1", "status": "pending"},
        900,
    )

    assert await downstream_store.get_client("client-1") is not None
    assert (await downstream_store.get_refresh_token("rt-1"))["user_id"] == "u1"
    assert await downstream_store.get_user_code("ABCD-EFGH") == "device-1"
    assert (await downstream_store.get_device_code("device-1"))["status"] == "pending"
    assert await redis_client.exists("jarvis-auth-server:oauth:client:client-1")
    assert await redis_client.exists("jarvis-registry:oauth:refresh:rt-1")
    assert await redis_client.exists("jarvis-registry:oauth:device:device-1")

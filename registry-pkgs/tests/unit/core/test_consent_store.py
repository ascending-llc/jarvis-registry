"""Exercise consent Lua scripts and transactions against an in-memory Redis."""

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, call, patch

import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis

from registry_pkgs.core.consent_store import (
    CLIENT_CONSENT_FIELD,
    LEGACY_CONSENT_GRANT_ID,
    PENDING_CONSENT_TTL_SECONDS,
    ConsentEntry,
    ConsentEntryKind,
    ConsentStore,
    PendingConsentStore,
    consent_grant_matches,
    effective_consent_grant_id,
)
from registry_pkgs.core.oauth_state_store import (
    CLIENT_TTL_SECONDS,
    DownstreamOAuthStateStore,
    OAuthClientStore,
    OAuthStateStore,
)

KEY_PREFIX = "jarvis-auth-server-test"
USER_ID = "0123456789abcdef01234567"
CONSENT_KEY = f"{KEY_PREFIX}:mcp:consent:user-1:client-1"


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[FakeAsyncRedis]:
    async with FakeAsyncRedis(decode_responses=True) as client:
        yield client


@pytest.fixture
def store(redis_client: FakeAsyncRedis) -> ConsentStore:
    return ConsentStore(redis_client=redis_client, key_prefix=KEY_PREFIX)


@pytest.mark.parametrize(
    ("field", "kind", "path"),
    [
        (CLIENT_CONSENT_FIELD, ConsentEntryKind.APP, ""),
        ("/github", ConsentEntryKind.MCP_SERVER, "/github"),
        ("agent:/github", ConsentEntryKind.A2A_AGENT, "/github"),
    ],
)
def test_consent_fields_round_trip(field: str, kind: ConsentEntryKind, path: str) -> None:
    entry = ConsentEntry.from_field(field)
    assert entry == ConsentEntry(kind, path)
    assert entry.to_field() == field


def test_legacy_server_path_is_readable_as_unknown() -> None:
    assert ConsentEntry(ConsentEntryKind.MCP_SERVER, "legacy").to_field() == "legacy"
    entry = ConsentEntry.from_field("legacy")
    assert entry == ConsentEntry(ConsentEntryKind.UNKNOWN, "legacy")
    with pytest.raises(ValueError, match="unknown"):
        entry.to_field()


@pytest.mark.parametrize("path", [CLIENT_CONSENT_FIELD, "agent:/github"])
@pytest.mark.asyncio
async def test_reserved_fields_are_rejected_as_server_paths(store: ConsentStore, path: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        ConsentEntry(ConsentEntryKind.MCP_SERVER, path).to_field()
    with pytest.raises(ValueError, match="reserved"):
        await store.has_server_consent(USER_ID, "client", path)
    with pytest.raises(ValueError, match="reserved"):
        await store.grant_server_consent(USER_ID, "client", path, require_app_consent=True)


@pytest.mark.asyncio
async def test_list_counts_empty_and_duplicate_scan_pages(
    store: ConsentStore, redis_client: FakeAsyncRedis, caplog: pytest.LogCaptureFixture
) -> None:
    prefix = f"{KEY_PREFIX}:mcp:consent:{USER_ID}:"
    pages = [(2, [f"{prefix}z"]), (4, []), (0, [f"{prefix}z", f"{prefix}a:1"])]
    with (
        caplog.at_level(logging.INFO),
        patch.object(redis_client, "scan", new_callable=AsyncMock, side_effect=pages) as scan,
    ):
        assert await store.list_client_ids(USER_ID) == ["a:1", "z"]
    assert scan.await_args_list == [call(cursor=i, match=f"{prefix}*", count=1000) for i in (0, 2, 4)]
    assert f"user_id={USER_ID} keys_found=2 scan_round_trips=3 elapsed_ms=" in caplog.text


@pytest.mark.parametrize("user_id", ["", "*", "not-an-object-id"])
@pytest.mark.asyncio
async def test_list_rejects_invalid_user_ids_before_scan(
    store: ConsentStore, redis_client: FakeAsyncRedis, user_id: str
) -> None:
    with patch.object(redis_client, "scan", new_callable=AsyncMock) as scan, pytest.raises(ValueError, match="user ID"):
        await store.list_client_ids(user_id)
    scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_and_get_entries_preserve_expiry_and_skip_vanished_hashes(
    store: ConsentStore, redis_client: FakeAsyncRedis
) -> None:
    key = f"{KEY_PREFIX}:mcp:consent:{USER_ID}:client-1"
    await redis_client.hset(key, mapping={CLIENT_CONSENT_FIELD: "grant-id", "/github": "1", "agent:helper": "1"})
    await redis_client.pexpire(key, 100_250)
    expires_at = await redis_client.pexpiretime(key)
    await store.grant_server_consent(USER_ID, "vanished", "/other", require_app_consent=False)
    await store.grant_server_consent(
        "1123456789abcdef01234567", "another-users-client", "/private", require_app_consent=False
    )

    client_ids = await store.list_client_ids(USER_ID)
    assert client_ids == ["client-1", "vanished"]
    await redis_client.delete(f"{KEY_PREFIX}:mcp:consent:{USER_ID}:vanished")
    with patch.object(redis_client, "pipeline", wraps=redis_client.pipeline) as pipeline:
        entries = await store.get_entries(USER_ID, client_ids)
        assert await store.get_entries(USER_ID, []) == {}
    pipeline.assert_called_once_with(transaction=False)
    assert set(entries) == {"client-1"}
    assert set(entries["client-1"]) == {
        ConsentEntry(ConsentEntryKind.APP, ""),
        ConsentEntry(ConsentEntryKind.MCP_SERVER, "/github"),
        ConsentEntry(ConsentEntryKind.A2A_AGENT, "helper"),
    }
    assert await redis_client.pexpiretime(key) == expires_at


@pytest.mark.asyncio
async def test_delete_clients_reports_only_the_users_stored_hashes(store: ConsentStore) -> None:
    other_user = "1123456789abcdef01234567"
    await store.grant_client_consent(USER_ID, "app")
    other_grant = await store.grant_client_consent(other_user, "app")

    assert await store.delete_clients(USER_ID, ["app", "missing", "app"]) == {"app": True, "missing": False}
    assert await store.delete_clients(USER_ID, ["app"]) == {"app": False}
    assert await store.get_client_grant_id(other_user, "app") == other_grant
    with pytest.raises(ValueError, match="Invalid user ID"):
        await store.delete_clients("*", ["app"])


@pytest.mark.asyncio
async def test_delete_entries_keeps_other_fields_and_expiry(store: ConsentStore, redis_client: FakeAsyncRedis) -> None:
    server = ConsentEntry(ConsentEntryKind.MCP_SERVER, "/shared")
    agent = ConsentEntry(ConsentEntryKind.A2A_AGENT, "/shared")
    missing = ConsentEntry(ConsentEntryKind.MCP_SERVER, "/missing")
    key = f"{KEY_PREFIX}:mcp:consent:{USER_ID}:app"
    await redis_client.hset(key, mapping={server.to_field(): "1", agent.to_field(): "1"})
    await redis_client.expire(key, 300)
    expires_at = await redis_client.pexpiretime(key)

    assert await store.delete_entries(USER_ID, "app", [server, missing, server]) == {server: True, missing: False}
    assert await redis_client.hgetall(key) == {agent.to_field(): "1"}
    assert await redis_client.pexpiretime(key) == expires_at
    assert await store.delete_entries(USER_ID, "app", [agent]) == {agent: True}
    assert not await redis_client.exists(key)


@pytest.mark.parametrize(
    "invalid",
    [
        ConsentEntry(ConsentEntryKind.APP, ""),
        ConsentEntry(ConsentEntryKind.UNKNOWN, "legacy"),
        ConsentEntry(ConsentEntryKind.MCP_SERVER, CLIENT_CONSENT_FIELD),
        ConsentEntry(ConsentEntryKind.MCP_SERVER, "agent:/reserved"),
    ],
)
@pytest.mark.asyncio
async def test_delete_entries_validates_whole_request_before_deletion(
    store: ConsentStore, invalid: ConsentEntry
) -> None:
    server = ConsentEntry(ConsentEntryKind.MCP_SERVER, "/server")
    app_grant = await store.grant_client_consent(USER_ID, "app")
    assert await store.grant_server_consent(USER_ID, "app", server.path, require_app_consent=True)

    with pytest.raises(ValueError):
        await store.delete_entries(USER_ID, "app", [server, invalid])
    assert await store.has_server_consent(USER_ID, "app", server.path)
    assert await store.get_client_grant_id(USER_ID, "app") == app_grant


@pytest.mark.asyncio
async def test_client_consent_uses_shared_hash_and_slides_ttl(
    redis_client: FakeAsyncRedis, store: ConsentStore
) -> None:
    assert await store.get_client_grant_id("user-1", "client-1") is None
    assert await redis_client.exists(CONSENT_KEY) == 0

    grant_id = await store.grant_client_consent("user-1", "client-1")

    assert isinstance(grant_id, str)
    assert grant_id and grant_id != LEGACY_CONSENT_GRANT_ID
    assert await redis_client.hget(CONSENT_KEY, CLIENT_CONSENT_FIELD) == grant_id
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(CONSENT_KEY) <= CLIENT_TTL_SECONDS
    await redis_client.expire(CONSENT_KEY, 100)

    assert await store.get_client_grant_id("user-1", "client-1") == grant_id
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(CONSENT_KEY) <= CLIENT_TTL_SECONDS


@pytest.mark.parametrize("existing_grant", [None, LEGACY_CONSENT_GRANT_ID, "existing-grant"])
@pytest.mark.asyncio
async def test_repeated_client_approval_preserves_the_grant_and_renews_ttl(
    redis_client: FakeAsyncRedis, store: ConsentStore, existing_grant: str | None
) -> None:
    if existing_grant is not None:
        await redis_client.hset(CONSENT_KEY, CLIENT_CONSENT_FIELD, existing_grant)

    grant_id = await store.grant_client_consent("user-1", "client-1")
    await redis_client.expire(CONSENT_KEY, 100)

    assert await store.grant_client_consent("user-1", "client-1") == grant_id
    if existing_grant is not None:
        assert grant_id == existing_grant
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(CONSENT_KEY) <= CLIENT_TTL_SECONDS


@pytest.mark.asyncio
async def test_concurrent_approvals_share_one_grant(store: ConsentStore) -> None:
    approvals = await asyncio.gather(*(store.grant_client_consent("user-1", "client-1") for _ in range(16)))
    grant_id = await store.get_client_grant_id("user-1", "client-1")
    assert grant_id is not None
    assert set(approvals) == {grant_id}


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.asyncio
async def test_reapproval_after_revocation_never_revives_old_credentials(
    redis_client: FakeAsyncRedis, store: ConsentStore, legacy: bool
) -> None:
    if legacy:
        await redis_client.hset(CONSENT_KEY, CLIENT_CONSENT_FIELD, LEGACY_CONSENT_GRANT_ID)
    old_grant_id = await store.grant_client_consent("user-1", "client-1")
    presented_grant_id = None if legacy else old_grant_id

    await redis_client.delete(CONSENT_KEY)
    assert not consent_grant_matches(await store.get_client_grant_id("user-1", "client-1"), presented_grant_id)

    new_grant_id = await store.grant_client_consent("user-1", "client-1")
    assert new_grant_id != old_grant_id
    assert not consent_grant_matches(new_grant_id, presented_grant_id)
    assert consent_grant_matches(new_grant_id, new_grant_id)


@pytest.mark.asyncio
async def test_missing_app_consent_does_not_slide_resource_hash_ttl(
    redis_client: FakeAsyncRedis, store: ConsentStore
) -> None:
    assert await store.grant_server_consent("user-1", "client-1", "/github", require_app_consent=False)
    await redis_client.expire(CONSENT_KEY, 100)

    assert await store.get_client_grant_id("user-1", "client-1") is None
    assert 99 <= await redis_client.ttl(CONSENT_KEY) <= 100


@pytest.mark.parametrize(
    ("stored", "presented", "matches"),
    [
        (None, None, False),
        (None, "g1", False),
        ("1", None, True),
        ("g1", None, False),
        ("g1", "g1", True),
        ("g2", "g1", False),
        ("1", "", False),
    ],
)
def test_consent_grant_matches(stored: str | None, presented: str | None, matches: bool) -> None:
    assert consent_grant_matches(stored, presented) is matches


@pytest.mark.parametrize(
    ("presented", "effective"),
    [(None, LEGACY_CONSENT_GRANT_ID), ("g1", "g1"), ("", "")],
)
def test_effective_consent_grant_id(presented: str | None, effective: str) -> None:
    assert effective_consent_grant_id(presented) == effective


@pytest.mark.parametrize("kind", ["server", "agent"])
@pytest.mark.asyncio
async def test_resource_consent_shares_client_hash_and_only_slides_ttl_on_hit(
    redis_client: FakeAsyncRedis, store: ConsentStore, kind: str
) -> None:
    grant = getattr(store, f"grant_{kind}_consent")
    has_consent = getattr(store, f"has_{kind}_consent")
    field = "/github" if kind == "server" else "agent:/github"

    assert await has_consent("user-1", "client-1", "/github") is False
    assert await grant("user-1", "client-1", "/github", require_app_consent=True) is False
    assert await redis_client.exists(CONSENT_KEY) == 0
    await redis_client.hset(CONSENT_KEY, "/legacy", "1")
    await redis_client.expire(CONSENT_KEY, 100)
    expires_at = await redis_client.pexpiretime(CONSENT_KEY)
    assert await grant("user-1", "client-1", "/github", require_app_consent=True) is False
    assert await redis_client.hgetall(CONSENT_KEY) == {"/legacy": "1"}
    assert await redis_client.pexpiretime(CONSENT_KEY) == expires_at
    await store.grant_client_consent("user-1", "client-1")
    await redis_client.expire(CONSENT_KEY, 100)
    assert await has_consent("user-1", "client-1", "/github") is False
    assert 99 <= await redis_client.ttl(CONSENT_KEY) <= 100

    assert await grant("user-1", "client-1", "/github", require_app_consent=True) is True
    assert await redis_client.hget(CONSENT_KEY, field) == "1"
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(CONSENT_KEY) <= CLIENT_TTL_SECONDS
    await redis_client.expire(CONSENT_KEY, 100)
    assert await has_consent("user-1", "client-1", "/github") is True
    assert CLIENT_TTL_SECONDS - 1 <= await redis_client.ttl(CONSENT_KEY) <= CLIENT_TTL_SECONDS


@pytest.mark.asyncio
async def test_agent_and_server_consent_fields_do_not_collide(
    redis_client: FakeAsyncRedis, store: ConsentStore
) -> None:
    await store.grant_server_consent("user-1", "client-1", "/shared", require_app_consent=False)

    assert await store.has_server_consent("user-1", "client-1", "/shared") is True
    assert await store.has_agent_consent("user-1", "client-1", "/shared") is False

    await store.grant_agent_consent("user-1", "client-1", "/shared", require_app_consent=False)

    assert await store.has_server_consent("user-1", "client-1", "/shared") is True
    assert await store.has_agent_consent("user-1", "client-1", "/shared") is True
    assert set(await redis_client.hkeys(CONSENT_KEY)) == {"/shared", "agent:/shared"}


@pytest.mark.asyncio
async def test_agent_consent_does_not_grant_same_path_server_consent(store: ConsentStore) -> None:
    await store.grant_agent_consent("user-1", "client-1", "/shared", require_app_consent=False)

    assert await store.has_agent_consent("user-1", "client-1", "/shared") is True
    assert await store.has_server_consent("user-1", "client-1", "/shared") is False


@pytest.mark.asyncio
async def test_pending_consent_peek_and_consume_are_one_shot(redis_client: FakeAsyncRedis) -> None:
    store = PendingConsentStore(redis_client=redis_client, key_prefix=KEY_PREFIX)
    payload = {"user_id": "user-1", "client_id": "client-1"}

    await store.save("nonce-1", payload)

    key = f"{KEY_PREFIX}:mcp:consent-pending:nonce-1"
    assert json.loads(await redis_client.get(key)) == payload
    assert PENDING_CONSENT_TTL_SECONDS - 1 <= await redis_client.ttl(key) <= PENDING_CONSENT_TTL_SECONDS
    assert await store.peek("nonce-1") == payload
    assert await store.consume("nonce-1") == payload
    assert await store.consume("nonce-1") is None


@pytest.mark.parametrize(
    "store_class", [ConsentStore, PendingConsentStore, OAuthClientStore, OAuthStateStore, DownstreamOAuthStateStore]
)
def test_public_store_io_is_async(store_class: type) -> None:
    for name, method in inspect.getmembers(store_class, inspect.isfunction):
        if not name.startswith("_"):
            assert inspect.iscoroutinefunction(method), f"{store_class.__name__}.{name}"

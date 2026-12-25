"""Unit tests for the stateless gateway's Redis client-info cache."""

from __future__ import annotations

import inspect
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fakeredis import FakeAsyncRedis
from mcp.types import ClientCapabilities, Implementation, InitializeRequestParams
from redis.exceptions import RedisError

from registry.core.config import settings
from registry.mcpgw.core.client_info_store import (
    ClientInfoCaptureMiddleware,
    ClientInfoStore,
    _replay,
    client_info_key,
)
from registry.mcpgw.tools.utils import get_client_params

PREFIX = "jarvis-registry"
USER_ID = "507f1f77bcf86cd799439011"
JWT_CONFIG = settings.jwt_token_config


def _params(name: str = "claude-code") -> InitializeRequestParams:
    return InitializeRequestParams(
        protocolVersion="2025-11-25",
        capabilities=ClientCapabilities(),
        clientInfo=Implementation(name=name, version="1.0"),
    )


@pytest.fixture
async def redis() -> AsyncIterator[FakeAsyncRedis]:
    async with FakeAsyncRedis(decode_responses=True) as client:
        yield client


@pytest.mark.parametrize("method", ["save", "load", "load_many_for_dcr", "delete_for_clients"])
def test_store_io_is_async(method: str) -> None:
    assert inspect.iscoroutinefunction(getattr(ClientInfoStore, method))


def test_client_info_key_dcr_form_for_mcp_client_id():
    ctx = {"user_id": USER_ID, "client_id": "mcp-client-abc"}
    assert client_info_key(PREFIX, ctx, JWT_CONFIG) == f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc"


def test_client_info_key_jti_form_for_shared_id_with_jti():
    ctx = {"user_id": USER_ID, "client_id": "user-generated", "jti": "jti-1"}
    assert client_info_key(PREFIX, ctx, JWT_CONFIG) == f"{PREFIX}:mcpgw:client:{USER_ID}:user-generated:jti-1"


def test_client_info_key_none_for_shared_id_without_jti():
    ctx = {"user_id": USER_ID, "client_id": "user-generated"}
    assert client_info_key(PREFIX, ctx, JWT_CONFIG) is None


def test_client_info_key_none_for_missing_user_id():
    ctx = {"user_id": None, "client_id": "mcp-client-abc"}
    assert client_info_key(PREFIX, ctx, JWT_CONFIG) is None


def test_client_info_key_none_for_empty_client_id():
    ctx = {"user_id": USER_ID, "client_id": ""}
    assert client_info_key(PREFIX, ctx, JWT_CONFIG) is None


# ------------------------------------------------------------------------- store


async def test_store_save_then_load_round_trips(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    key = "k1"

    with patch.object(redis, "set", wraps=redis.set) as write:
        await store.save(key, _params("vscode"))
    assert write.call_args.kwargs["ex"] == 2_592_000
    loaded = await store.load(key)

    assert loaded is not None
    assert loaded.client_info.name == "vscode"
    # Only the three persisted fields are stored.
    assert set(json.loads(await redis.get(key))) == {"clientInfo", "capabilities", "protocolVersion"}


async def test_store_loads_v1_shape_camelcase_entry(redis: FakeAsyncRedis) -> None:
    """An entry written by v1 code (camelCase JSON) still validates and loads under v2."""
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    key = "k-v1"
    await redis.set(
        key,
        json.dumps(
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "legacy-client", "version": "0.9"},
            }
        ),
    )

    loaded = await store.load(key)

    assert loaded is not None
    assert loaded.client_info.name == "legacy-client"
    assert loaded.protocol_version == "2025-11-25"


async def test_store_load_returns_none_on_miss(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    assert await store.load("absent") is None


async def test_store_load_returns_none_on_parse_error(redis: FakeAsyncRedis) -> None:
    await redis.set("bad", "{not valid json")
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    assert await store.load("bad") is None


async def test_store_load_returns_none_on_redis_error(redis: FakeAsyncRedis) -> None:
    redis.get = AsyncMock(side_effect=RedisError("boom"))
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    assert await store.load("k1") is None


async def test_load_many_for_dcr_reads_user_keys_in_one_batch(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    client_ids = ["mcp-client-abc", "mcp-client-missing", "mcp-client-invalid"]
    keys = [f"{PREFIX}:mcpgw:client:{USER_ID}:{client_id}" for client_id in client_ids]
    await store.save(keys[0], _params("vscode"))
    await store.save(f"{PREFIX}:mcpgw:client:another-user:{client_ids[1]}", _params("other"))
    await redis.set(keys[2], "{invalid")

    with patch.object(redis, "execute_command", wraps=redis.execute_command) as commands:
        loaded = await store.load_many_for_dcr(USER_ID, client_ids)
    commands.assert_awaited_once()
    assert commands.await_args.args == ("MGET", *keys)
    assert loaded == {
        "mcp-client-abc": _params("vscode"),
        "mcp-client-missing": None,
        "mcp-client-invalid": None,
    }


async def test_load_many_for_dcr_skips_empty_input_and_propagates_read_failure(redis: FakeAsyncRedis) -> None:
    redis.mget = AsyncMock(side_effect=RedisError("boom"))
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)

    assert await store.load_many_for_dcr(USER_ID, []) == {}
    redis.mget.assert_not_awaited()
    with pytest.raises(RedisError):
        await store.load_many_for_dcr(USER_ID, ["mcp-client-abc"])


async def test_delete_for_clients_matches_exact_ids_with_or_without_jti_in_one_scan(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    user_prefix = f"{PREFIX}:mcpgw:client:{USER_ID}:"
    targets = ["mcp-client-test", "user-generated"]
    selected = [user_prefix + targets[0], user_prefix + targets[1] + ":one", user_prefix + targets[1] + ":two"]
    preserved = [
        user_prefix + "mcp-client-test-other",
        user_prefix + "user-generated-other:one",
        f"{PREFIX}:mcpgw:client:another-user:user-generated:one",
        f"{PREFIX}:oauth:client:mcp-client-test",
    ]
    await redis.mset(dict.fromkeys(selected + preserved, "cached"))

    with patch.object(redis, "scan_iter", wraps=redis.scan_iter) as scan:
        assert await store.delete_for_clients(USER_ID, set(targets)) == len(selected)
        scan.assert_called_once_with(match=f"{user_prefix}*", count=1000)

    assert {key async for key in redis.scan_iter()} == set(preserved)
    assert await store.delete_for_clients(USER_ID, set(targets)) == 0


async def test_delete_for_clients_rejects_invalid_user_before_scan(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    with patch.object(redis, "scan_iter") as scan, pytest.raises(ValueError, match="Invalid user ID"):
        await store.delete_for_clients("*", {"user-generated"})
    scan.assert_not_called()


async def test_delete_all_for_user_removes_every_client_key_for_user(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    user_prefix = f"{PREFIX}:mcpgw:client:{USER_ID}:"
    owned = [
        user_prefix + "mcp-client-test",
        user_prefix + "user-generated:jti-1",
        user_prefix + "jarvis-headless-agent:jti-2",
        user_prefix + "jarvis-registry-client:jti-3",
    ]
    preserved = [
        f"{PREFIX}:mcpgw:client:000000000000000000000012:mcp-client-test",
        f"{PREFIX}:oauth:client:mcp-client-test",
    ]
    await redis.mset(dict.fromkeys(owned + preserved, "cached"))

    with patch.object(redis, "scan_iter", wraps=redis.scan_iter) as scan:
        assert await store.delete_all_for_user(USER_ID) == len(owned)
        scan.assert_called_once_with(match=f"{user_prefix}*", count=1000)

    assert {key async for key in redis.scan_iter()} == set(preserved)
    assert await store.delete_all_for_user(USER_ID) == 0


async def test_delete_all_for_user_rejects_invalid_user_before_scan(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    with patch.object(redis, "scan_iter") as scan, pytest.raises(ValueError, match="Invalid user ID"):
        await store.delete_all_for_user("not-an-object-id")
    scan.assert_not_called()


def _scope(method: str = "POST", user: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "http", "method": method, "state": {"user": user} if user is not None else {}}


async def _run_middleware(middleware: ClientInfoCaptureMiddleware, scope: dict, body: bytes) -> bytes:
    """Drive the ASGI middleware with one POST body; return the body the inner app received."""
    received: dict[str, bytes] = {}

    async def receive() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    async def inner_app(scope, receive, send) -> None:
        chunks = []
        more = True
        while more:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        received["body"] = b"".join(chunks)

    middleware._app = inner_app  # type: ignore[assignment]
    await middleware(scope, receive, lambda msg: None)
    return received["body"]


@pytest.mark.asyncio
async def test_middleware_saves_on_initialize_and_passes_body_through(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]

    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _params().model_dump(mode="json")}
    ).encode()
    scope = _scope(user={"user_id": USER_ID, "client_id": "mcp-client-abc"})

    passed_through = await _run_middleware(middleware, scope, body)

    assert passed_through == body
    assert await redis.exists(f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc")


@pytest.mark.asyncio
async def test_middleware_does_not_save_for_other_methods(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]

    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}).encode()
    scope = _scope(user={"user_id": USER_ID, "client_id": "mcp-client-abc"})

    passed_through = await _run_middleware(middleware, scope, body)

    assert passed_through == body
    assert await redis.dbsize() == 0


@pytest.mark.asyncio
async def test_replay_delegates_to_original_receive_after_body():
    """After the buffered body, the wrapped receive MUST delegate to the original receive — never
    synthesize an http.disconnect. A synthetic disconnect would trip the SSE response's disconnect
    monitor and cancel the whole response (and its in-flight progress notifications) immediately."""
    calls = {"n": 0}

    async def original():
        calls["n"] += 1
        return {"type": "http.disconnect"}

    wrapped = _replay(b"hello", original)

    first = await wrapped()
    assert first == {"type": "http.request", "body": b"hello", "more_body": False}
    assert calls["n"] == 0  # body replayed without touching the original receive

    second = await wrapped()
    assert second == {"type": "http.disconnect"}
    assert calls["n"] == 1  # later calls delegate to the real receive, not a synthetic disconnect


@pytest.mark.asyncio
async def test_middleware_skips_capture_for_unauthenticated_request(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]

    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _params().model_dump(mode="json")}
    ).encode()
    scope = _scope(user=None)  # no authenticated user on the scope

    passed_through = await _run_middleware(middleware, scope, body)

    assert passed_through == body
    assert await redis.dbsize() == 0


@pytest.mark.asyncio
async def test_middleware_does_not_dispatch_request_after_disconnect(redis: FakeAsyncRedis) -> None:
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "synthetic", "arguments": {}},
        }
    ).encode()
    messages = [
        {"type": "http.request", "body": body, "more_body": True},
        {"type": "http.disconnect"},
    ]
    inner_called = False

    async def receive() -> dict:
        return messages.pop(0)

    async def inner_app(scope, receive, send) -> None:
        nonlocal inner_called
        inner_called = True

    middleware._app = inner_app  # type: ignore[assignment]
    await middleware(_scope(user={"user_id": USER_ID, "client_id": "mcp-client-abc"}), receive, lambda msg: None)

    assert inner_called is False
    assert await redis.dbsize() == 0


@pytest.mark.asyncio
async def test_middleware_passes_malformed_body_through_without_raising(redis: FakeAsyncRedis) -> None:
    """A non-JSON body (that still trips the cheap 'initialize' pre-filter) must pass through
    untouched — a parse error here must never break the request, the gateway's top risk."""
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]

    body = b'{"method": "initialize" this is not valid json'
    scope = _scope(user={"user_id": USER_ID, "client_id": "mcp-client-abc"})

    passed_through = await _run_middleware(middleware, scope, body)

    assert passed_through == body
    assert await redis.dbsize() == 0


@pytest.mark.asyncio
async def test_middleware_lets_request_through_when_redis_raises(redis: FakeAsyncRedis) -> None:
    redis.set = AsyncMock(side_effect=RedisError("boom"))
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    middleware = ClientInfoCaptureMiddleware(None, lambda: store)  # type: ignore[arg-type]

    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _params().model_dump(mode="json")}
    ).encode()
    scope = _scope(user={"user_id": USER_ID, "client_id": "mcp-client-abc"})

    passed_through = await _run_middleware(middleware, scope, body)

    assert passed_through == body
    assert await redis.dbsize() == 0


# ----------------------------------------------------------------- get_client_params


def _ctx(redis: FakeAsyncRedis, user: dict[str, Any] | None):
    store = ClientInfoStore(redis, PREFIX, JWT_CONFIG)
    state = SimpleNamespace()
    if user is not None:
        state.user = user
    request = SimpleNamespace(state=state)
    lifespan_context = SimpleNamespace(client_info_store=store)
    request_context = SimpleNamespace(request=request, lifespan_context=lifespan_context)
    # These exercise the legacy (2025-11-25) Redis-cache source of get_client_params.
    return SimpleNamespace(request_context=request_context, protocol_version="2025-11-25")


async def test_get_client_params_at_most_one_get_per_request(redis: FakeAsyncRedis) -> None:
    await ClientInfoStore(redis, PREFIX, JWT_CONFIG).save(
        f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc", _params("vscode")
    )
    ctx = _ctx(redis, {"user_id": USER_ID, "client_id": "mcp-client-abc"})

    with patch.object(redis, "get", wraps=redis.get) as reader:
        first = await get_client_params(ctx)
        second = await get_client_params(ctx)

    assert first is not None and first.client_info.name == "vscode"
    assert second is first
    reader.assert_called_once_with(f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc")


async def test_get_client_params_returns_none_on_miss(redis: FakeAsyncRedis) -> None:
    ctx = _ctx(redis, {"user_id": USER_ID, "client_id": "mcp-client-abc"})

    with patch.object(redis, "get", wraps=redis.get) as reader:
        assert await get_client_params(ctx) is None
        # A miss is memoized too: a second call does not hit Redis again.
        assert await get_client_params(ctx) is None
    reader.assert_called_once_with(f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc")


async def test_get_client_params_returns_none_and_memoizes_on_redis_error(redis: FakeAsyncRedis) -> None:
    redis.get = AsyncMock(side_effect=RedisError("boom"))
    ctx = _ctx(redis, {"user_id": USER_ID, "client_id": "mcp-client-abc"})

    assert await get_client_params(ctx) is None
    assert await get_client_params(ctx) is None
    redis.get.assert_awaited_once_with(f"{PREFIX}:mcpgw:client:{USER_ID}:mcp-client-abc")

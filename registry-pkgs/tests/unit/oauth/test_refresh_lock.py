import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import anyio
import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from registry_pkgs.oauth import refresh_lock as refresh_lock_module
from registry_pkgs.oauth.errors import OAuthCoordinationError
from registry_pkgs.oauth.refresh_lock import REFRESH_LOCK_TTL_MS, RefreshLease, refresh_lock, refresh_lock_key

LOCK_ARGS = {"key_prefix": "jarvis", "user_id": "user-1", "server_id": "server-1"}
KEY = refresh_lock_key(**LOCK_ARGS)


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh_lock_module, "REFRESH_LOCK_POLL_SECONDS", 0.01)


@pytest.fixture
def contended(redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Signal only once a waiter's SET NX has actually lost to the holder."""
    event = asyncio.Event()
    redis_set = redis_client.set

    async def observed_set(*args: Any, **kwargs: Any) -> bool | None:
        result = await redis_set(*args, **kwargs)
        if not result:
            event.set()
        return result

    monkeypatch.setattr(redis_client, "set", observed_set)
    return event


def test_key_format() -> None:
    assert KEY == "jarvis:oauth:refresh-lock:user-1:server-1"


@pytest.mark.asyncio
async def test_acquire_and_release(redis_client: FakeAsyncRedis) -> None:
    async with refresh_lock(redis_client, **LOCK_ARGS) as lease:
        assert lease is not None
        assert await redis_client.get(KEY) == lease.owner
        assert 0 < await redis_client.pttl(KEY) <= REFRESH_LOCK_TTL_MS
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for_result", [False, True], ids=["acquire-after-release", "observe-result"])
async def test_contended_waiter_after_release(
    redis_client: FakeAsyncRedis, contended: asyncio.Event, wait_for_result: bool
) -> None:
    async def waiter() -> RefreshLease | None:
        async with refresh_lock(redis_client, **LOCK_ARGS, wait_for_result=wait_for_result) as lease:
            owner = await redis_client.get(KEY)
            assert owner == (lease.owner if lease else None)
            return lease

    async with asyncio.TaskGroup() as tasks:
        async with refresh_lock(redis_client, **LOCK_ARGS):
            task = tasks.create_task(waiter())
            await asyncio.wait_for(contended.wait(), timeout=5)
            assert not task.done()
    assert (task.result() is None) == wait_for_result
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
async def test_timeout_raises_refresh_in_progress(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refresh_lock_module, "REFRESH_LOCK_WAIT_SECONDS", 0.05)
    await redis_client.set(KEY, "someone-else")
    with pytest.raises(OAuthCoordinationError, match="refresh already in progress"):
        async with refresh_lock(redis_client, **LOCK_ARGS):
            pytest.fail("unexpected acquisition")
    assert await redis_client.get(KEY) == "someone-else"


@pytest.mark.asyncio
async def test_redis_command_timeout_marks_lease_lost(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refresh_lock_module, "REFRESH_COMMAND_SECONDS", 0.01)
    lease = RefreshLease(redis_client, KEY)
    command = AsyncMock(side_effect=asyncio.Event().wait)
    with pytest.raises(OAuthCoordinationError, match="coordination unavailable") as error:
        await lease.command(command)
    assert isinstance(error.value.__cause__, TimeoutError)
    assert lease.lost
    command.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_acquire_redis_error_propagates(redis_client: FakeAsyncRedis) -> None:
    with (
        patch.object(redis_client, "set", AsyncMock(side_effect=RedisConnectionError)),
        pytest.raises(OAuthCoordinationError, match="coordination unavailable"),
    ):
        async with refresh_lock(redis_client, **LOCK_ARGS):
            pytest.fail("unexpected acquisition")


@pytest.mark.asyncio
async def test_release_redis_error_is_swallowed(redis_client: FakeAsyncRedis, caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(redis_client, "eval", AsyncMock(side_effect=RedisConnectionError)):
        async with refresh_lock(redis_client, **LOCK_ARGS):
            pass
    assert "refresh lock release failed" in caplog.text
    assert 0 < await redis_client.pttl(KEY) <= REFRESH_LOCK_TTL_MS


@pytest.mark.asyncio
async def test_no_memory_fallback() -> None:
    with pytest.raises(OAuthCoordinationError, match="requires Redis"):
        async with refresh_lock(None, **LOCK_ARGS):
            pytest.fail("unexpected acquisition")


@pytest.mark.asyncio
async def test_release_only_deletes_own_token(redis_client: FakeAsyncRedis) -> None:
    async with refresh_lock(redis_client, **LOCK_ARGS):
        await redis_client.set(KEY, "new-owner")
    assert await redis_client.get(KEY) == "new-owner"


@pytest.mark.asyncio
async def test_lost_owner_cannot_renew_or_delete_new_owner(redis_client: FakeAsyncRedis) -> None:
    async with refresh_lock(redis_client, **LOCK_ARGS) as lease:
        assert lease is not None
        await redis_client.set(KEY, "new-owner")
        with pytest.raises(OAuthCoordinationError, match="lease lost"):
            await lease.ensure_owned()
    assert await redis_client.get(KEY) == "new-owner"
    assert await redis_client.pttl(KEY) == -1  # The old owner did not extend the new lease.


@pytest.mark.asyncio
async def test_cancelled_waiter_preserves_owner(redis_client: FakeAsyncRedis, contended: asyncio.Event) -> None:
    await redis_client.set(KEY, "someone-else", px=REFRESH_LOCK_TTL_MS)

    async def waiter() -> None:
        async with refresh_lock(redis_client, **LOCK_ARGS, wait_for_result=True):
            pytest.fail("unexpected acquisition")

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(waiter())
        await asyncio.wait_for(contended.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await redis_client.get(KEY) == "someone-else"


@pytest.mark.asyncio
async def test_cancel_after_redis_acquires_before_client_receives_reply(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    acquired = asyncio.Event()
    redis_set = redis_client.set

    async def set_without_reply(*args: Any, **kwargs: Any) -> None:
        await redis_set(*args, **kwargs)
        acquired.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(redis_client, "set", set_without_reply)

    async def acquire() -> None:
        async with refresh_lock(redis_client, **LOCK_ARGS):
            pytest.fail("the caller never received the acquisition reply")

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(acquire())
        await asyncio.wait_for(acquired.wait(), timeout=5)
        assert await redis_client.exists(KEY)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
async def test_cancelled_holder_releases_lock(redis_client: FakeAsyncRedis) -> None:
    entered = asyncio.Event()

    async def holder() -> None:
        async with refresh_lock(redis_client, **LOCK_ARGS):
            entered.set()
            await asyncio.Event().wait()

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(holder())
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_cancel", [False, True], ids=["asyncio-task", "anyio-scope"])
async def test_cancellation_during_release_waits_for_redis(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch, scope_cancel: bool
) -> None:
    releasing, finish = asyncio.Event(), asyncio.Event()
    redis_eval = redis_client.eval
    scope = anyio.CancelScope()

    async def delayed_eval(*args: Any) -> Any:
        releasing.set()
        await finish.wait()
        return await redis_eval(*args)

    monkeypatch.setattr(redis_client, "eval", delayed_eval)

    async def holder() -> None:
        with scope:
            async with refresh_lock(redis_client, **LOCK_ARGS):
                pass
            pytest.fail("cancellation was swallowed")

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(holder())
        try:
            await releasing.wait()
            if scope_cancel:
                scope.cancel()
            else:
                task.cancel()
            await anyio.wait_all_tasks_blocked()
            assert not task.done()
        finally:
            finish.set()

    assert scope.cancelled_caught if scope_cancel else task.cancelled()
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
async def test_cancellation_while_joining_heartbeat_reaches_caller(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, stopping, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def heartbeat(self: RefreshLease) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await finish.wait()

    monkeypatch.setattr(RefreshLease, "heartbeat", heartbeat)

    async def holder() -> None:
        async with refresh_lock(redis_client, **LOCK_ARGS):
            await started.wait()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(holder())
        try:
            await stopping.wait()
            task.cancel()
        finally:
            finish.set()

    assert task.cancelled()
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
async def test_timeout_inside_held_lease_is_not_reported_as_refresh_in_progress(redis_client: FakeAsyncRedis) -> None:
    with pytest.raises(TimeoutError, match="IdP call timed out"):
        async with refresh_lock(redis_client, **LOCK_ARGS):
            raise TimeoutError("IdP call timed out")
    assert not await redis_client.exists(KEY)


@pytest.mark.asyncio
async def test_held_lease_outlives_acquire_wait_without_cancelling_body(
    redis_client: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refresh_lock_module, "REFRESH_LOCK_WAIT_SECONDS", 0.05)
    async with refresh_lock(redis_client, **LOCK_ARGS):
        await asyncio.sleep(0.1)
    assert not await redis_client.exists(KEY)

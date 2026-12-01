"""Redis-only refresh leases. Each command has a finite budget (`REFRESH_COMMAND_SECONDS`).

A lease coordinates IdP calls; conditional Mongo transactions protect token commits.
It cannot undo a request already processed by an external IdP after lease loss.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

import anyio
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .errors import OAuthCoordinationError

logger = logging.getLogger(__name__)

REFRESH_LOCK_TTL_MS = 30_000
REFRESH_LOCK_POLL_SECONDS = 0.2
REFRESH_LOCK_WAIT_SECONDS = 15.0
REFRESH_COMMAND_SECONDS = 2.0
REFRESH_IN_PROGRESS_MESSAGE = "Token refresh already in progress; retry"
_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


def refresh_lock_key(key_prefix: str, user_id: str, server_id: str) -> str:
    return f"{key_prefix}:oauth:refresh-lock:{user_id}:{server_id}"


class RefreshLease:
    def __init__(self, redis_client: Redis, key: str) -> None:
        self.redis = redis_client
        self.key = key
        self.owner = uuid.uuid4().hex
        self.lost = False

    async def command[T](self, fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        try:
            async with asyncio.timeout(REFRESH_COMMAND_SECONDS):
                return await fn(*args, **kwargs)
        except (RedisError, TimeoutError) as exc:
            self.lost = True
            raise OAuthCoordinationError("OAuth coordination unavailable; retry") from exc

    async def ensure_owned(self) -> None:
        if self.lost or not await self.command(
            self.redis.eval, _RENEW_SCRIPT, 1, self.key, self.owner, REFRESH_LOCK_TTL_MS
        ):
            self.lost = True
            raise OAuthCoordinationError("OAuth refresh lease lost; retry")

    async def heartbeat(self) -> None:
        try:
            while True:
                await asyncio.sleep(REFRESH_LOCK_TTL_MS / 3000)
                await self.ensure_owned()
        except OAuthCoordinationError:
            self.lost = True

    async def release(self) -> None:
        try:
            await self.command(self.redis.eval, _RELEASE_SCRIPT, 1, self.key, self.owner)
        except OAuthCoordinationError:
            logger.warning("OAuth refresh lock release failed; lease expiry will clean up")


async def _finish_lease(lease: RefreshLease, heartbeat: asyncio.Task[None] | None) -> None:
    """Stop renewals and release our lease even if the request is being cancelled."""
    with anyio.CancelScope(shield=True):
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
        finally:
            await lease.release()


@asynccontextmanager
async def refresh_lock(
    redis_client: Redis,
    *,
    key_prefix: str,
    user_id: str,
    server_id: str,
    wait_for_result: bool = False,
) -> AsyncIterator[RefreshLease | None]:
    if redis_client is None:
        raise OAuthCoordinationError("OAuth refresh requires Redis")
    lease = RefreshLease(redis_client, refresh_lock_key(key_prefix, user_id, server_id))
    heartbeat: asyncio.Task[None] | None = None
    try:
        try:
            async with asyncio.timeout(REFRESH_LOCK_WAIT_SECONDS):
                acquired = await lease.command(
                    redis_client.set, lease.key, lease.owner, nx=True, px=REFRESH_LOCK_TTL_MS
                )
                while not acquired:
                    await asyncio.sleep(REFRESH_LOCK_POLL_SECONDS)
                    if wait_for_result:
                        if not await lease.command(redis_client.exists, lease.key):
                            break
                    else:
                        acquired = await lease.command(
                            redis_client.set, lease.key, lease.owner, nx=True, px=REFRESH_LOCK_TTL_MS
                        )
        except TimeoutError as exc:
            raise OAuthCoordinationError(REFRESH_IN_PROGRESS_MESSAGE) from exc
        if not acquired:
            yield None
            return
        heartbeat = asyncio.create_task(lease.heartbeat())
        # No operation budget: cancelling an in-flight IdP refresh could discard a refresh
        # token the IdP already rotated. The OAuth client's HTTP timeout bounds that call,
        # the heartbeat keeps the lease meanwhile, and ensure_owned() guards the commit.
        yield lease
    finally:
        # Joining the shielded child lets cleanup finish before caller cancellation propagates.
        async with anyio.create_task_group() as cleanup:
            cleanup.start_soon(_finish_lease, lease, heartbeat)

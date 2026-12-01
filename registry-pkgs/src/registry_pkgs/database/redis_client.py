"""Centralized Redis connection management for the registry."""

import asyncio
import logging

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.connection import parse_url

from ..core.config import RedisConfig

logger = logging.getLogger(__name__)

REDIS_MAX_CONNECTIONS = 50
REDIS_POOL_TIMEOUT_SECONDS = 5


async def create_async_redis_client(config: RedisConfig) -> Redis:
    """Return a connected client that owns its bounded, waiting connection pool."""
    client = None
    try:
        # from_url gives the URI precedence over all kwargs. Only the two pool limits are fixed here.
        options = {
            "decode_responses": True,
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
            "health_check_interval": 30,
            **parse_url(config.redis_uri),
            "max_connections": REDIS_MAX_CONNECTIONS,
            "timeout": REDIS_POOL_TIMEOUT_SECONDS,
        }
        pool = BlockingConnectionPool(**options)
        client = Redis.from_pool(pool)
        await client.ping()
    except asyncio.CancelledError:
        await close_async_redis_client(client)
        raise
    except Exception as exc:
        await close_async_redis_client(client)
        raise RuntimeError(f"Redis connection failed: {exc}") from exc
    return client


async def close_async_redis_client(client: Redis | None) -> None:
    """Release the client's connections without interrupting other shutdown steps."""
    if client is None:
        return
    try:
        await client.aclose()
    except Exception as exc:
        logger.error("Error closing async Redis connection: %s", exc)

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis

from registry_pkgs.oauth.flow_state_manager import FlowStateManager


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[FakeAsyncRedis]:
    async with FakeAsyncRedis(decode_responses=True) as client:
        yield client


@pytest.fixture
def manager(redis_client: FakeAsyncRedis) -> FlowStateManager:
    return FlowStateManager(redis_client, redis_key_prefix="jarvis-registry")

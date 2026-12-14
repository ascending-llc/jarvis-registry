"""Redis-backed OAuth flow persistence and atomic callback consumption."""

import asyncio
from math import ceil
from time import monotonic
from unittest.mock import AsyncMock, patch

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from registry_pkgs.oauth.errors import OAuthFlowStorageError
from registry_pkgs.oauth.redis_flow_storage import RedisFlowStorage
from registry_pkgs.oauth.schemas import (
    MCPOAuthFlowMetadata,
    OAuthClientInformation,
    OAuthFlow,
    OAuthFlowStatus,
    OAuthMetadata,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def storage(redis_client: FakeAsyncRedis) -> RedisFlowStorage:
    return RedisFlowStorage(redis_client, redis_key_prefix="test")


@pytest.fixture
def flow() -> OAuthFlow:
    return OAuthFlow(
        flow_id="flow-1",
        server_id="server-1",
        server_name="",
        user_id="user-1",
        code_verifier="verifier",
        state="state",
    )


async def test_save_sets_hash_and_expiry_in_one_transaction(
    storage: RedisFlowStorage, redis_client: FakeAsyncRedis, flow: OAuthFlow
) -> None:
    key = "test:oauth_flow:flow:flow-1"
    ttl = 120
    started = monotonic()
    with patch.object(redis_client, "pipeline", wraps=redis_client.pipeline) as pipeline:
        saved = await storage.save_flow(flow, ttl)

    assert saved
    pipeline.assert_called_once_with(transaction=True)
    assert await redis_client.hget(key, "state") == flow.state
    remaining = await redis_client.ttl(key)
    assert ttl - ceil(monotonic() - started) <= remaining <= ttl
    assert await storage.get_flow(flow.flow_id) == flow


async def test_concurrent_callbacks_consume_a_pending_flow_once(storage: RedisFlowStorage, flow: OAuthFlow) -> None:
    await storage.save_flow(flow)
    results = await asyncio.gather(
        storage.consume_flow(flow.flow_id, flow.state),
        storage.consume_flow(flow.flow_id, flow.state),
    )

    assert results.count(flow) == 1
    assert results.count(None) == 1
    assert await storage.get_flow(flow.flow_id) is None


async def test_completed_flow_is_not_consumed_even_with_matching_state(
    storage: RedisFlowStorage, flow: OAuthFlow
) -> None:
    flow.status = OAuthFlowStatus.COMPLETED
    await storage.save_flow(flow)
    consumed = await storage.consume_flow(flow.flow_id, flow.state)

    assert consumed is None
    assert await storage.get_flow(flow.flow_id) == flow


async def test_batch_read_isolates_bad_records(
    storage: RedisFlowStorage, redis_client: FakeAsyncRedis, flow: OAuthFlow
) -> None:
    await storage.save_flow(flow)
    await redis_client.hset("test:oauth_flow:flow:invalid", mapping={"flow_id": "invalid"})

    with patch.object(redis_client, "pipeline", wraps=redis_client.pipeline) as pipeline:
        results = await storage.get_flows([flow.flow_id, "missing", "invalid"])

    pipeline.assert_called_once_with(transaction=False)
    assert results[flow.flow_id] == flow
    assert results["missing"] is None
    assert isinstance(results["invalid"], OAuthFlowStorageError)


async def test_consume_maps_redis_failure(
    storage: RedisFlowStorage, redis_client: FakeAsyncRedis, flow: OAuthFlow
) -> None:
    with (
        patch.object(redis_client, "eval", AsyncMock(side_effect=RedisConnectionError)),
        pytest.raises(OAuthFlowStorageError, match="storage unavailable"),
    ):
        await storage.consume_flow(flow.flow_id, flow.state)


async def test_batch_read_maps_redis_failure(storage: RedisFlowStorage, redis_client: FakeAsyncRedis) -> None:
    with (
        patch.object(type(redis_client.pipeline()), "execute", side_effect=RedisConnectionError),
        pytest.raises(OAuthFlowStorageError, match="storage unavailable"),
    ):
        await storage.get_flows(["flow-1"])


async def test_endpoint_binding_survives_redis_round_trip(storage: RedisFlowStorage) -> None:
    metadata = MCPOAuthFlowMetadata(
        server_name="atlassian",
        server_path="/atlassian",
        server_id="65f000000000000000000001",
        user_id="user-1",
        authorization_url="https://auth.example.com/authorize",
        state="state-1",
        code_verifier="verifier-1",
        client_info=OAuthClientInformation(client_id="client-1"),
        metadata=OAuthMetadata(
            authorization_endpoint="https://auth.example.com/authorize",
            token_endpoint="https://auth.example.com/token",
        ),
        endpoint_binding="v1:deadbeef",
    )
    flow = OAuthFlow(
        flow_id="flow-binding",
        server_id="65f000000000000000000001",
        server_name="atlassian",
        user_id="user-1",
        code_verifier="verifier-1",
        state="state-1",
        metadata=metadata,
    )

    assert await storage.save_flow(flow, 120)
    loaded = await storage.get_flow("flow-binding")

    assert loaded is not None
    assert loaded.metadata is not None
    assert loaded.metadata.endpoint_binding == "v1:deadbeef"

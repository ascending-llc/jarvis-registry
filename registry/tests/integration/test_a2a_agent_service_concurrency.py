"""Real-Mongo races between an A2A agent write and an independent writer."""

import os
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from a2a.types import AgentCard, TransportProtocol
from beanie import PydanticObjectId, init_beanie
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from registry.schemas.a2a_agent_api_schemas import AgentUpdateRequest
from registry.services.a2a_agent_service import A2AAgentService
from registry_pkgs.core.exceptions import A2AAgentCardTransportException, ConcurrentModificationException
from registry_pkgs.models.a2a_agent import A2AAgent, AgentConfig, WellKnownConfig

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def mongo() -> AsyncIterator[AsyncMongoClient]:
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to a MongoDB replica set for the A2A write races")
    name = f"a2a_write_test_{uuid4().hex}"
    async with AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000) as client:
        try:
            await init_beanie(database=client[name], document_models=[A2AAgent])
            yield client
        finally:
            await client.drop_database(name)


@pytest_asyncio.fixture
async def agent(mongo: AsyncMongoClient) -> A2AAgent:
    card = AgentCard(
        name="Race agent",
        description="Original card",
        url="https://agent.example.test",
        version="1.0",
        capabilities={},
        defaultInputModes=["text/plain"],
        defaultOutputModes=["text/plain"],
        skills=[],
        preferredTransport=TransportProtocol.jsonrpc,
    )
    return await A2AAgent(
        path="race-agent",
        card=card,
        config=AgentConfig(title=card.name, url=card.url, type="jsonrpc", enabled=True),
        wellKnown=WellKnownConfig(enabled=True, lastSyncStatus="success", lastSyncVersion=card.version),
        author=PydanticObjectId(),
    ).insert()


@pytest.fixture
def service() -> A2AAgentService:
    return A2AAgentService(a2a_agent_repo=None)


async def _compete(agent: A2AAgent, race: str) -> dict[str, Any] | None:
    collection = A2AAgent.get_pymongo_collection()
    query = {"_id": agent.id}
    if race == "delete":
        assert (await collection.delete_one(query)).deleted_count == 1
        return None
    if race == "update":
        changes = {"config.enabled": False, "updatedAt": agent.updatedAt + timedelta(seconds=1)}
    else:
        # Neither a raw tag edit nor a vector requeue advances updatedAt.
        changes = {
            "tags": ["concurrent"],
            "vectorSyncPendingAt": agent.updatedAt + timedelta(minutes=5),
            "vectorSyncAttempts": 2,
        }
    assert (await collection.update_one(query, {"$set": changes})).modified_count == 1
    return await collection.find_one(query)


@pytest.mark.parametrize("operation", ["sync", "toggle"])
@pytest.mark.parametrize("race", ["update", "delete", "unversioned"])
async def test_agent_write_race(agent: A2AAgent, service: A2AAgentService, operation: str, race: str) -> None:
    collection = A2AAgent.get_pymongo_collection()
    original_get = A2AAgent.get
    competitor = None

    async def fetch(**kwargs: Any) -> AgentCard:
        nonlocal competitor
        competitor = await _compete(agent, race)
        return agent.card.model_copy(update={"version": "2.0", "description": "New card"})

    async def load_then_compete(*args: Any, **kwargs: Any) -> A2AAgent:
        nonlocal competitor
        loaded = await original_get(*args, **kwargs)
        assert loaded is not None
        competitor = await _compete(loaded, race)
        return loaded

    seam = (
        patch.object(A2AAgent, "get", side_effect=load_then_compete)
        if operation == "toggle"
        else patch.object(service, "_resolve_agent_card_with_fallback", side_effect=fetch)
    )
    with (
        seam as competing_write,
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(ConcurrentModificationException) if race != "unversioned" else nullcontext(),
    ):
        if operation == "toggle":
            await service.toggle_agent_status(str(agent.id), enabled=False)
        else:
            await service.sync_wellknown(str(agent.id))

    competing_write.assert_awaited_once()
    if race == "delete":
        schedule.assert_not_called()
        assert await collection.count_documents({}) == 0
    elif race == "update":
        schedule.assert_not_called()
        assert competitor is not None
        assert await collection.find_one({"_id": agent.id}) == competitor
    else:
        schedule.assert_called_once()
        stored = await collection.find_one({"_id": agent.id})
        assert stored["tags"] == ["concurrent"]
        assert stored["vectorSyncAttempts"] == 0
        assert stored["vectorSyncPendingAt"] != competitor["vectorSyncPendingAt"]
        if operation == "toggle":
            assert stored["config"]["enabled"] is False
        else:
            assert stored["card"]["version"] == stored["wellKnown"]["lastSyncVersion"] == "2.0"


@pytest.mark.parametrize("race", ["update", "delete", "unversioned", "before-load"])
async def test_patch_url_in_transaction(
    mongo: AsyncMongoClient, agent: A2AAgent, service: A2AAgentService, race: str
) -> None:
    collection = A2AAgent.get_pymongo_collection()
    new_url = "https://new.example.test"
    competitor = await _compete(agent, "unversioned") if race == "before-load" else None

    async def fetch(url: str) -> AgentCard:
        nonlocal competitor
        if race != "before-load":
            competitor = await _compete(agent, race)
        return agent.card.model_copy(update={"url": url, "version": "2.0"})

    # Once the transaction has read the agent, even a raw edit without a new updatedAt conflicts.
    with (
        patch.object(service, "_fetch_agent_card_from_url", side_effect=fetch) as capture,
        pytest.raises(PyMongoError) if race != "before-load" else nullcontext() as error,
    ):
        async with mongo.start_session() as session, await session.start_transaction():
            await service.update_agent(str(agent.id), AgentUpdateRequest(url=new_url), session=session)

    capture.assert_awaited_once_with(new_url)
    stored = await collection.find_one({"_id": agent.id})
    if race != "before-load":
        assert error.value.has_error_label("TransientTransactionError")
        assert stored == competitor
        if race == "delete":
            assert await collection.count_documents({}) == 0
        else:
            assert competitor is not None
    else:
        assert stored["config"]["url"].rstrip("/") == new_url
        assert stored["card"]["version"] == "2.0"
        assert stored["tags"] == ["concurrent"]
        assert stored["vectorSyncAttempts"] == 0


@pytest.mark.parametrize("race", ["update", "delete"])
async def test_stale_transport_failure_preserves_competing_write(
    agent: A2AAgent, service: A2AAgentService, race: str
) -> None:
    collection = A2AAgent.get_pymongo_collection()
    transport_error = A2AAgentCardTransportException("card unavailable")
    competitor = None

    async def fetch(**kwargs: Any) -> AgentCard:
        nonlocal competitor
        competitor = await _compete(agent, race)
        raise transport_error

    with (
        patch.object(service, "_resolve_agent_card_with_fallback", side_effect=fetch),
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(A2AAgentCardTransportException) as error,
    ):
        await service.sync_wellknown(str(agent.id))

    assert error.value is transport_error
    schedule.assert_not_called()
    assert await collection.find_one({"_id": agent.id}) == competitor
    if race == "delete":
        assert await collection.count_documents({}) == 0
    else:
        assert competitor["wellKnown"]["lastSyncStatus"] == "success"


@pytest.mark.parametrize("hash_state", ["original", "missing", "stale"])
async def test_failure_after_replacing_card_persists_only_sync_error(
    agent: A2AAgent, service: A2AAgentService, hash_state: str
) -> None:
    collection = A2AAgent.get_pymongo_collection()
    query = {"_id": agent.id}
    update: dict[str, dict[str, Any]] = {"$set": {"updatedAt": datetime(2020, 1, 1, tzinfo=UTC)}}
    if hash_state == "missing":
        update["$unset"] = {"vectorContentHash": ""}
    elif hash_state == "stale":
        update["$set"]["vectorContentHash"] = "historical-hash"
    await collection.update_one(query, update)
    before = await collection.find_one(query)
    new_card = agent.card.model_copy(update={"name": "Replacement card", "version": "2.0"})
    failure = RuntimeError("could not save refreshed card")

    def fail_after_replacing_card(loaded: A2AAgent) -> datetime:
        assert loaded.card == new_card
        raise failure

    with (
        patch.object(service, "_resolve_agent_card_with_fallback", return_value=new_card),
        patch.object(service, "_mark_vector_sync_pending", side_effect=fail_after_replacing_card),
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(RuntimeError) as error,
    ):
        await service.sync_wellknown(str(agent.id))

    assert error.value is failure
    schedule.assert_not_called()
    stored = await collection.find_one(query)
    assert stored["updatedAt"] > before["updatedAt"]
    before["updatedAt"] = stored["updatedAt"]
    before["wellKnown"].update(lastSyncStatus="failed", syncError="Well-known sync failed (RuntimeError)")
    assert stored == before

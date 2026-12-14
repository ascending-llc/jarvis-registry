"""Real-Mongo races between MCP operations and an independent MongoDB writer."""

import os
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from beanie import PydanticObjectId, init_beanie
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from registry.core.mcp_client import MCPServerData
from registry.schemas.server_api_schemas import ServerUpdateRequest
from registry.services.server_service import ServerServiceV1
from registry.services.vector_sync_reconciler import VectorSyncReconciler
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.models import ExtendedMCPServer

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def mongo() -> AsyncIterator[AsyncMongoClient]:
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to a MongoDB replica set for the MCP write races")
    database_name = f"mcp_write_test_{uuid4().hex}"
    async with AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000) as client:
        try:
            await init_beanie(database=client[database_name], document_models=[ExtendedMCPServer])
            yield client
        finally:
            await client.drop_database(database_name)


@pytest_asyncio.fixture
async def server(mongo: AsyncMongoClient) -> ExtendedMCPServer:
    return await ExtendedMCPServer(
        serverName="race",
        normalizedServerName="race",
        author=PydanticObjectId(),
        config={
            "url": "https://mcp.example.test",
            "enabled": True,
            "toolFunctions": {"keep": {"mcpToolName": "keep"}, "obsolete": {"mcpToolName": "obsolete"}},
        },
        registryDisabledTools=["keep", "obsolete"],
    ).insert()


@pytest.fixture
def service() -> ServerServiceV1:
    return ServerServiceV1(user_service=Mock(), token_service=Mock(), oauth_service=Mock(), mcp_server_repo=None)


async def _compete(server: ExtendedMCPServer, race: str) -> dict[str, Any] | None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    if race == "delete":
        assert (await collection.delete_one(query)).deleted_count == 1
        return None
    changes = {
        # Outside page_content, so a raw write that leaves updatedAt alone keeps the content hash exact.
        "numStars": 7,
        "registryOAuth": {
            "revision": "concurrent",
            "serverUrl": server.config["url"],
            "discoveredAt": server.updatedAt,
        },
    }
    if race == "update":
        changes["updatedAt"] = server.updatedAt + timedelta(seconds=1)
    assert (await collection.update_one(query, {"$set": changes})).modified_count == 1
    return await collection.find_one(query)


@pytest.mark.parametrize("race", ["update", "delete", "unversioned"])
@pytest.mark.parametrize(
    ("operation", "expected_write"),
    [
        ("enable", {"config.enabled": True, "config.tools": "keep", "registryDisabledTools": ["keep"]}),
        ("disable", {"config.enabled": False}),
        ("refresh", {"lastConnected": {"$type": "date"}, "config.tools": "keep"}),
        ("refresh-failure", {"errorMessage": "upstream failed", "lastError": {"$type": "date"}}),
        ("disabled-tools", {"registryDisabledTools": []}),
        (
            "registration",
            {"config.capabilities": '{"tools": {}}', "config.prompts": [], "config.tools": {"$exists": False}},
        ),
    ],
)
async def test_mcp_write_race(
    server: ExtendedMCPServer, service: ServerServiceV1, race: str, operation: str, expected_write: dict[str, Any]
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    if operation == "enable":
        await collection.update_one({"_id": server.id}, {"$set": {"config.enabled": False}})
    original_get = service.get_server_by_id
    as_written_by_competitor = None
    upstream_failed = operation == "refresh-failure"

    async def capture(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        nonlocal as_written_by_competitor
        as_written_by_competitor = await _compete(loaded, race)
        if upstream_failed:
            return MCPServerData(None, None, None, None, error_message="upstream failed")
        return MCPServerData(tools=[{"name": "keep"}], resources=None, prompts=[], capabilities={"tools": {}})

    async def load_then_compete(*args: Any, **kwargs: Any) -> ExtendedMCPServer:
        nonlocal as_written_by_competitor
        loaded = await original_get(*args, **kwargs)
        assert loaded is not None
        as_written_by_competitor = await _compete(loaded, race)
        return loaded

    if operation in ("disable", "disabled-tools"):
        seam = patch.object(service, "get_server_by_id", side_effect=load_then_compete)
    else:
        seam = patch.object(service, "retrieve_from_server", side_effect=capture)
    raises_conflict = race != "unversioned" and operation not in ("refresh-failure", "registration")
    server_id = str(server.id)
    with (
        seam as competing_write,
        patch.object(service, "schedule_vector_sync", wraps=service.schedule_vector_sync) as schedule,
        pytest.raises(ConcurrentModificationException) if raises_conflict else nullcontext(),
    ):
        if operation in ("enable", "disable"):
            await service.toggle_server_status(server_id, enabled=operation == "enable")
        elif operation in ("refresh", "refresh-failure"):
            result = await service.refresh_server_capabilities(server_id)
            assert result["status"] == ("failed" if upstream_failed else "success")
        elif operation == "disabled-tools":
            await service.update_disabled_tools(server_id, [])
        else:
            await service.fetch_registration_capabilities(server.id, "user")

    competing_write.assert_awaited_once()
    if race == "delete":
        schedule.assert_not_called()
        assert await collection.count_documents({}) == 0
    elif race == "update":
        schedule.assert_not_called()
        assert as_written_by_competitor is not None
        assert await collection.find_one({"_id": server.id}) == as_written_by_competitor
    else:
        assert as_written_by_competitor is not None
        assert await collection.find_one(
            {
                "_id": server.id,
                "registryOAuth": as_written_by_competitor["registryOAuth"],
                "numStars": 7,
                **expected_write,
            }
        )


@pytest.mark.parametrize("refresh_succeeds", [True, False], ids=["new-marker", "keep-backoff"])
async def test_refresh_racing_vector_requeue_preserves_marker_and_attempts_together(
    server: ExtendedMCPServer, service: ServerServiceV1, refresh_succeeds: bool
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    prior_marker = server.updatedAt.replace(microsecond=0) - timedelta(hours=1)
    await collection.update_one(query, {"$set": {"vectorSyncPendingAt": prior_marker, "vectorSyncAttempts": 0}})
    requeued_marker: datetime | None = None
    committed: list[tuple[datetime | None, int]] = []

    async def capture(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        nonlocal requeued_marker
        await VectorSyncReconciler._requeue(ExtendedMCPServer, loaded, server.updatedAt + timedelta(minutes=1))
        requeued = await collection.find_one(query)
        assert requeued["updatedAt"] == loaded.updatedAt
        assert requeued["vectorSyncAttempts"] == 1
        requeued_marker = requeued["vectorSyncPendingAt"]
        if refresh_succeeds:
            return MCPServerData(tools=[], resources=[], prompts=[], capabilities={})
        return MCPServerData(None, None, None, None, error_message="upstream unavailable")

    async def observe_write(loaded: ExtendedMCPServer, **kwargs: Any) -> bool:
        written = await guarded_set(loaded, **kwargs)
        if written:
            committed.append((loaded.vectorSyncPendingAt, loaded.vectorSyncAttempts))
        return written

    with (
        patch.object(service, "retrieve_from_server", side_effect=capture),
        patch("registry.services.server_service.guarded_set", side_effect=observe_write),
    ):
        result = await service.refresh_server_capabilities(str(server.id))

    assert result["status"] == ("success" if refresh_succeeds else "failed")
    stored = await collection.find_one(query)
    assert committed == [(stored["vectorSyncPendingAt"], stored["vectorSyncAttempts"])]
    if refresh_succeeds:
        assert stored["vectorSyncPendingAt"] not in (prior_marker, requeued_marker)
        assert stored["vectorSyncAttempts"] == 0
    else:
        assert committed == [(requeued_marker, 1)]


@pytest.mark.parametrize("race", ["update", "delete", "unversioned", "before-load"])
async def test_patch_in_transaction(
    mongo: AsyncMongoClient, server: ExtendedMCPServer, service: ServerServiceV1, race: str
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    # An unchanged OAuth URL keeps this PATCH from intentionally clearing registryOAuth.
    await collection.update_one(query, {"$set": {"config.requiresOAuth": True}})
    original_get = service.get_server_by_id
    competitor = None

    async def load_then_compete(*args: Any, **kwargs: Any) -> ExtendedMCPServer:
        nonlocal competitor
        assert kwargs["session"].in_transaction
        loaded = await original_get(*args, **kwargs)
        assert loaded is not None
        if race != "before-load":
            competitor = await _compete(loaded, race)
        return loaded

    if race == "before-load":
        competitor = await _compete(server, "unversioned")
    # MongoDB conflicts on the whole document once the transaction has taken its snapshot, even
    # for a raw write that leaves updatedAt untouched. Such a write can coexist if committed before the read.
    with (
        patch.object(service, "get_server_by_id", side_effect=load_then_compete),
        pytest.raises(PyMongoError) if race != "before-load" else nullcontext() as error,
    ):
        async with mongo.start_session() as session, await session.start_transaction():
            await service.update_server(
                str(server.id), ServerUpdateRequest(path="/updated"), session=session, can_change_endpoints=True
            )

    if race != "before-load":
        assert error.value.has_error_label("TransientTransactionError")
        assert await collection.find_one(query) == competitor
        if race == "delete":
            assert await collection.count_documents({}) == 0
        else:
            assert competitor is not None
    else:
        stored = await collection.find_one(query)
        assert stored["path"] == "/updated"
        assert stored["numStars"] == 7
        assert stored["registryOAuth"] == competitor["registryOAuth"]


async def test_failed_reenable_leaves_enabled_server_untouched(
    server: ExtendedMCPServer, service: ServerServiceV1
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    before = await collection.find_one({"_id": server.id})
    assert before["config"]["enabled"] is True
    capture = AsyncMock(return_value=MCPServerData(None, None, None, None, error_message="upstream failed"))
    with (
        patch.object(service, "retrieve_from_server", capture),
        pytest.raises(ValueError, match="Failed to fetch tools"),
    ):
        await service.toggle_server_status(str(server.id), enabled=True)
    assert await collection.find_one({"_id": server.id}) == before

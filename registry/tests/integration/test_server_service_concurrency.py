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
        "tags": ["concurrent"],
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
                "tags": ["concurrent"],
                **expected_write,
            }
        )


@pytest.mark.parametrize("operation", ["registration", "refresh"])
@pytest.mark.parametrize(
    ("stored_tags", "change_tags"),
    [(["original"], True), (None, True), (None, False)],
    ids=["tagged-server", "legacy-missing-tags", "unchanged-legacy-server"],
)
async def test_same_capture_uses_latest_tags_for_vector_sync(
    mongo: AsyncMongoClient, service: ServerServiceV1, operation: str, stored_tags: list[str] | None, change_tags: bool
) -> None:
    prompts = [{"name": "summarize"}]
    server = await ExtendedMCPServer(
        serverName="same-capture",
        normalizedServerName="same-capture",
        author=PydanticObjectId(),
        tags=stored_tags or [],
        config={
            "url": "https://mcp.example.test",
            "capabilities": "{}",
            "tools": "",
            "toolFunctions": {},
            "prompts": prompts,
        },
    ).insert()
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    if stored_tags is None:
        await collection.update_one(query, {"$unset": {"tags": ""}})

    async def capture(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        if change_tags:
            # Only the raw writer changes embedding content, without advancing updatedAt.
            result = await collection.update_one(
                {**query, "updatedAt": loaded.updatedAt}, {"$set": {"tags": ["concurrent"]}}
            )
            assert result.modified_count == 1
        return MCPServerData(tools=[], resources=None, prompts=prompts, capabilities={})

    with (
        patch.object(service, "retrieve_from_server", side_effect=capture) as fetch,
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        if operation == "registration":
            await service.fetch_registration_capabilities(server.id, "user")
        else:
            assert (await service.refresh_server_capabilities(str(server.id)))["status"] == "success"

    fetch.assert_awaited_once()
    schedule.assert_called_once()
    stored = await ExtendedMCPServer.get(server.id)
    assert stored is not None
    assert stored.tags == (["concurrent"] if change_tags else [])
    assert stored.vectorSyncPendingAt is not None
    stored_hash = stored.vectorContentHash
    stored.refresh_content_hash()
    assert stored_hash == stored.vectorContentHash
    assert (stored_hash != server.vectorContentHash) is change_tags
    assert schedule.call_args.args[0].full_resync is change_tags


@pytest.mark.parametrize("operation", ["refresh-failure", "registration-without-listings"])
@pytest.mark.parametrize("tag_edit", ["before-load", "during-capture", "unchanged"])
async def test_tag_changes_queue_vector_work_on_paths_without_a_plan(
    server: ExtendedMCPServer, service: ServerServiceV1, operation: str, tag_edit: str
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    committed: list[tuple[str | None, datetime | None]] = []
    original_hash = server.vectorContentHash

    async def edit_tags() -> None:
        result = await collection.update_one(query, {"$set": {"tags": ["new-tag"]}})
        assert result.modified_count == 1

    async def capture(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        if tag_edit == "during-capture":
            await edit_tags()
        if operation == "refresh-failure":
            return MCPServerData(None, None, None, None, error_message="upstream unavailable")
        return MCPServerData(tools=[], resources=None, prompts=None, capabilities={"tools": {}})

    async def observe_committed_write(loaded: ExtendedMCPServer, **kwargs: Any) -> bool:
        written = await guarded_set(loaded, **kwargs)
        if written:
            # These values are merged from Mongo's find_one_and_update result.
            committed.append((loaded.vectorContentHash, loaded.vectorSyncPendingAt))
        return written

    if tag_edit == "before-load":
        await edit_tags()
    with (
        patch.object(service, "retrieve_from_server", side_effect=capture) as fetch,
        patch("registry.services.server_service.guarded_set", side_effect=observe_committed_write),
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        if operation == "refresh-failure":
            result = await service.refresh_server_capabilities(str(server.id))
            assert result["status"] == "failed"
            assert result["status_message"] == "upstream unavailable"
            assert result["write_conflicted"] is False
        else:
            assert await service.fetch_registration_capabilities(server.id, "user") is None

    fetch.assert_awaited_once()
    schedule.assert_not_called()
    stored = await ExtendedMCPServer.get(server.id)
    assert stored is not None
    if operation == "refresh-failure":
        assert stored.errorMessage == "upstream unavailable"
    else:
        assert stored.config["capabilities"] == '{"tools": {}}'
    changed = tag_edit != "unchanged"
    assert stored.tags == (["new-tag"] if changed else [])
    assert (stored.vectorSyncPendingAt is not None) is changed
    stored_hash = stored.vectorContentHash
    assert (stored_hash != original_hash) is changed
    assert committed == [(stored_hash, stored.vectorSyncPendingAt)]
    stored.refresh_content_hash()
    assert stored.vectorContentHash == stored_hash


async def test_reverted_tag_edit_preserves_existing_vector_retry(
    server: ExtendedMCPServer, service: ServerServiceV1
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    prior_marker = server.updatedAt.replace(microsecond=0) - timedelta(hours=1)
    await collection.update_one(
        query, {"$set": {"tags": ["temporary"], "vectorSyncPendingAt": prior_marker, "vectorSyncAttempts": 3}}
    )

    async def revert_tags(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        assert loaded.tags == ["temporary"]
        await collection.update_one(query, {"$set": {"tags": server.tags}})
        return MCPServerData(None, None, None, None, error_message="upstream unavailable")

    with patch.object(service, "retrieve_from_server", side_effect=revert_tags):
        result = await service.refresh_server_capabilities(str(server.id))

    assert result["write_conflicted"] is False
    stored = await ExtendedMCPServer.get(server.id)
    assert stored.tags == server.tags
    assert stored.vectorContentHash == server.vectorContentHash
    assert (stored.vectorSyncPendingAt, stored.vectorSyncAttempts) == (prior_marker, 3)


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


@pytest.mark.parametrize("operation", ["registration", "refresh"])
@pytest.mark.parametrize("second_write", ["update", "delete", "unversioned"])
async def test_second_race_during_capture_retry(
    server: ExtendedMCPServer, service: ServerServiceV1, operation: str, second_write: str
) -> None:
    collection = ExtendedMCPServer.get_pymongo_collection()
    query = {"_id": server.id}
    attempts = 0
    after_second_write = None

    async def capture(loaded: ExtendedMCPServer, **kwargs: Any) -> MCPServerData:
        # Force the initial tag guard to miss, keeping the captured configuration version valid.
        await collection.update_one(query, {"$set": {"tags": ["first edit"]}})
        return MCPServerData(tools=[], resources=None, prompts=[], capabilities={})

    async def race_on_retry(loaded: ExtendedMCPServer, **kwargs: Any) -> bool:
        nonlocal attempts, after_second_write
        attempts += 1
        if attempts == 2:
            after_second_write = await _compete(loaded, second_write)
        return await guarded_set(loaded, **kwargs)

    with (
        patch.object(service, "retrieve_from_server", side_effect=capture) as fetch,
        patch("registry.services.server_service.guarded_set", side_effect=race_on_retry),
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        if operation == "registration":
            await service.fetch_registration_capabilities(server.id, "user")
        else:
            with pytest.raises(ConcurrentModificationException):
                await service.refresh_server_capabilities(str(server.id))

    fetch.assert_awaited_once()
    schedule.assert_not_called()
    assert attempts == 2
    if second_write == "delete":
        assert await collection.count_documents({}) == 0
    else:
        assert after_second_write is not None
        assert await collection.find_one(query) == after_second_write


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
            await service.update_server(str(server.id), ServerUpdateRequest(path="/updated"), session=session)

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
        assert stored["tags"] == ["concurrent"]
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

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from beanie import Document, Insert, Update, before_event, init_beanie
from pydantic import Field
from pymongo import AsyncMongoClient

from registry_pkgs.database.guarded_write import guarded_set

pytestmark = pytest.mark.asyncio


class _Thing(Document):
    """A state-managed model shaped like the ones the guarded-write series converts."""

    name: str
    description: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    contentHash: str | None = None
    updatedAt: datetime | None = None
    # Written only by raw update_one in production code (like vectorSyncPendingAt); never set in memory.
    rawMarker: str | None = None

    class Settings:
        name = "guarded_things"
        use_state_management = True
        keep_nulls = False

    @before_event(Insert, Update)
    def stamp(self) -> None:
        self.updatedAt = datetime.now(UTC)
        self.contentHash = _hash(self)


def _hash(thing: _Thing) -> str:
    payload = json.dumps({"name": thing.name, "config": thing.config, "tags": thing.tags}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


@pytest_asyncio.fixture
async def mongo():
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to run real-Mongo guarded-write tests")
    db_name = f"guarded_write_test_{uuid4().hex}"
    client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    await init_beanie(database=client[db_name], document_models=[_Thing])
    try:
        yield client
    finally:
        await client.drop_database(db_name)
        await client.close()


def _coll():
    return _Thing.get_pymongo_collection()


async def _load_inserted(**fields: Any) -> _Thing:
    thing = _Thing(name="a", config={"enabled": False, "url": "u", "headers": {"x": "1"}}, **fields)
    await thing.insert()
    loaded = await _Thing.get(thing.id)
    assert loaded is not None
    return loaded


async def _stored(thing: _Thing) -> dict[str, Any]:
    raw = await _coll().find_one({"_id": thing.id})
    assert raw is not None
    return raw


async def test_guard_match_writes_only_diffed_paths_and_keeps_concurrent_sibling(mongo):
    thing = await _load_inserted()
    expected = {"updatedAt": thing.updatedAt}
    await _coll().update_one({"_id": thing.id}, {"$set": {"config.timeout": 30}})

    thing.config["enabled"] = True
    assert await guarded_set(thing, expected=expected) is True

    stored = await _stored(thing)
    assert stored["config"] == {"enabled": True, "url": "u", "headers": {"x": "1"}, "timeout": 30}


async def test_guard_miss_returns_false_and_leaves_stored_document_unchanged(mongo):
    thing = await _load_inserted()
    expected = {"updatedAt": thing.updatedAt}
    await _coll().update_one({"_id": thing.id}, {"$set": {"updatedAt": thing.updatedAt + timedelta(seconds=5)}})
    before = await _stored(thing)

    thing.name = "changed"
    assert await guarded_set(thing, expected=expected) is False

    assert await _stored(thing) == before
    assert thing.name == "changed"  # left as mutated; the caller discards it


async def test_deleted_document_returns_false_without_upsert(mongo):
    thing = await _load_inserted()
    expected = {"updatedAt": thing.updatedAt}
    await _coll().delete_one({"_id": thing.id})

    thing.name = "changed"
    assert await guarded_set(thing, expected=expected) is False

    assert await _coll().count_documents({}) == 0


async def test_raw_written_top_level_field_absent_in_memory_survives(mongo):
    thing = await _load_inserted()
    expected = {"updatedAt": thing.updatedAt}
    await _coll().update_one({"_id": thing.id}, {"$set": {"rawMarker": "pending"}})

    thing.tags = ["t"]
    assert await guarded_set(thing, expected=expected) is True

    stored = await _stored(thing)
    assert stored["rawMarker"] == "pending"
    assert stored["tags"] == ["t"]
    assert thing.rawMarker == "pending"  # merged back from the stored document


async def test_top_level_field_set_to_none_in_memory_is_unset(mongo):
    thing = await _load_inserted(description="d")
    assert "description" in await _stored(thing)

    thing.description = None
    assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}) is True

    assert "description" not in await _stored(thing)


async def test_update_hooks_run(mongo):
    thing = await _load_inserted()
    loaded_updated_at = (await _stored(thing))["updatedAt"]

    thing.tags = ["new"]
    assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}) is True

    stored = await _stored(thing)
    assert stored["updatedAt"] > loaded_updated_at
    assert stored["contentHash"] == _hash(thing)


async def test_success_merges_stored_state_so_a_second_guarded_set_matches(mongo):
    thing = await _load_inserted()

    thing.name = "b"
    assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}) is True
    assert thing.updatedAt == (await _stored(thing))["updatedAt"]

    thing.name = "c"
    assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}) is True
    assert (await _stored(thing))["name"] == "c"


async def test_nested_key_removed_in_memory_is_unset_and_concurrent_sibling_survives(mongo):
    thing = await _load_inserted()
    expected = {"updatedAt": thing.updatedAt}
    await _coll().update_one({"_id": thing.id}, {"$set": {"config.timeout": 30}})

    del thing.config["headers"]
    assert await guarded_set(thing, expected=expected) is True

    stored = await _stored(thing)
    assert "headers" not in stored["config"]
    assert stored["config"]["timeout"] == 30


async def test_explicit_fields_write_only_listed_paths(mongo):
    thing = await _load_inserted()

    thing.name = "not-written"
    thing.config["enabled"] = True
    thing.config["url"] = "not-written"
    assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}, fields=["config.enabled"]) is True

    stored = await _stored(thing)
    assert stored["config"]["enabled"] is True
    assert stored["config"]["url"] == "u"
    assert stored["name"] == "a"


async def test_explicit_fields_also_write_hook_changed_fields(mongo):
    thing = await _load_inserted()
    loaded_updated_at = thing.updatedAt
    other = await _Thing.get(thing.id)  # a second writer holding the same loaded state
    assert other is not None

    thing.tags = ["t"]
    assert await guarded_set(thing, expected={"updatedAt": loaded_updated_at}, fields=["tags"]) is True

    stored = await _stored(thing)
    assert stored["tags"] == ["t"]
    assert stored["updatedAt"] > loaded_updated_at
    assert stored["contentHash"] == _hash(thing)
    assert thing.updatedAt == stored["updatedAt"]

    # updatedAt advanced, so the second writer's guard now misses instead of overwriting the change.
    other.tags = ["lost"]
    assert await guarded_set(other, expected={"updatedAt": loaded_updated_at}, fields=["tags"]) is False
    assert (await _stored(thing))["tags"] == ["t"]


async def test_works_inside_a_transaction(mongo):
    thing = await _load_inserted()

    thing.name = "committed"
    async with mongo.start_session() as session:
        async with await session.start_transaction():
            assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}, session=session) is True

    assert (await _stored(thing))["name"] == "committed"


async def test_aborted_transaction_writes_nothing(mongo):
    class _Rollback(Exception):
        pass

    thing = await _load_inserted()
    before = await _stored(thing)

    thing.name = "rolled-back"
    with pytest.raises(_Rollback):
        async with mongo.start_session() as session:
            async with await session.start_transaction():
                assert await guarded_set(thing, expected={"updatedAt": thing.updatedAt}, session=session) is True
                raise _Rollback

    assert await _stored(thing) == before


async def test_no_saved_state_raises_runtime_error(mongo):
    thing = await _load_inserted()
    # Built with the constructor rather than loaded, so it has an id but no saved state.
    unloaded = _Thing(id=thing.id, name="a")
    assert unloaded.get_saved_state() is None

    with pytest.raises(RuntimeError, match="saved state"):
        await guarded_set(unloaded, expected={"updatedAt": thing.updatedAt})


async def test_missing_id_raises_value_error(mongo):
    with pytest.raises(ValueError, match="id is None"):
        await guarded_set(_Thing(name="new"), expected={})

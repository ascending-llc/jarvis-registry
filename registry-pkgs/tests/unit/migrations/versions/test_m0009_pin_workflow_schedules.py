from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from beanie import PydanticObjectId
from pymongo import UpdateOne

from registry_pkgs.migrations.versions import m0009_pin_workflow_schedules as migration


class _AsyncCursor:
    def __init__(self, docs: list[dict]) -> None:
        self._docs = list(docs)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._docs:
            raise StopAsyncIteration
        return self._docs.pop(0)


@pytest.mark.asyncio
async def test_m0009_backfills_run_as_and_workflow_version_idempotently() -> None:
    wf_1 = PydanticObjectId()
    wf_2 = PydanticObjectId()
    wf_missing = PydanticObjectId()
    sched_1 = PydanticObjectId()
    sched_2 = PydanticObjectId()
    sched_orphan = PydanticObjectId()

    schedules_col = SimpleNamespace(
        update_many=AsyncMock(return_value=SimpleNamespace(matched_count=3, modified_count=3)),
        find=lambda query, projection: (
            _AsyncCursor(
                [
                    {"_id": sched_1, "workflow_definition_id": wf_1},
                    {"_id": sched_2, "workflow_definition_id": wf_2},
                    {"_id": sched_orphan, "workflow_definition_id": wf_missing},
                ]
            )
            if query == {"workflow_version": {"$exists": False}}
            else _AsyncCursor([])
        ),
        bulk_write=AsyncMock(return_value=SimpleNamespace(matched_count=2, modified_count=2)),
    )
    definitions_col = SimpleNamespace(
        find=lambda query, projection: _AsyncCursor(
            [
                {"_id": wf_1, "version": 4},
                {"_id": wf_2, "version": 1},
            ]
        ),
    )
    db = {
        "workflow_schedules": schedules_col,
        "workflow_definitions": definitions_col,
    }

    await migration.up(db)

    # 1. run_as_user_id update_many filters out already migrated docs and uses only $set
    run_as_filter, run_as_pipeline = schedules_col.update_many.await_args.args
    assert run_as_filter == {"run_as_user_id": {"$exists": False}}
    assert run_as_pipeline == [{"$set": {"run_as_user_id": "$created_by"}}]

    # 2. workflow_version bulk_write uses CAS UpdateOne with $set only and skips missing workflow
    schedules_col.bulk_write.assert_awaited_once()
    ops = schedules_col.bulk_write.await_args.args[0]
    assert schedules_col.bulk_write.await_args.kwargs == {"ordered": False}
    assert len(ops) == 2
    assert all(isinstance(op, UpdateOne) for op in ops)
    by_id = {op._filter["_id"]: op for op in ops}
    assert set(by_id.keys()) == {sched_1, sched_2}
    assert sched_orphan not in by_id
    assert by_id[sched_1]._filter == {"_id": sched_1, "workflow_version": {"$exists": False}}
    assert by_id[sched_1]._doc == {"$set": {"workflow_version": 4}}
    assert by_id[sched_2]._filter == {"_id": sched_2, "workflow_version": {"$exists": False}}
    assert by_id[sched_2]._doc == {"$set": {"workflow_version": 1}}


@pytest.mark.asyncio
async def test_m0009_skips_bulk_write_when_all_workflows_missing() -> None:
    sched_orphan = PydanticObjectId()
    wf_missing = PydanticObjectId()

    schedules_col = SimpleNamespace(
        update_many=AsyncMock(return_value=SimpleNamespace(matched_count=0, modified_count=0)),
        find=lambda query, projection: _AsyncCursor([{"_id": sched_orphan, "workflow_definition_id": wf_missing}]),
        bulk_write=AsyncMock(),
    )
    definitions_col = SimpleNamespace(
        find=lambda query, projection: _AsyncCursor([]),
    )
    db = {
        "workflow_schedules": schedules_col,
        "workflow_definitions": definitions_col,
    }

    await migration.up(db)

    schedules_col.bulk_write.assert_not_awaited()

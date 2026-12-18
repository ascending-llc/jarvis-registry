"""Backfill ``run_as_user_id`` and ``workflow_version`` on existing workflow schedules.

AS-2095 pins every ``WorkflowSchedule`` to a specific ``WorkflowDefinition.version`` and
runs scheduled executions as ``run_as_user_id`` (the last confirmer) instead of always
tracking the latest definition under ``created_by``.

Backfill rules:
- ``run_as_user_id``: set to ``created_by`` on schedules missing ``run_as_user_id``.
- ``workflow_version``: set to the parent ``WorkflowDefinition.version`` at migration time
  via batched compare-and-swap ``UpdateOne`` operations; schedules whose parent workflow is
  missing are skipped (the worker disables them on claim).

Idempotency & concurrency: every read and write filters on ``{"<field>": {"$exists": False}}``
and uses only ``$set`` updates, so re-runs and partial runs are safe and values written
concurrently by new-code pods are never overwritten.
"""

import asyncio
import logging
from typing import Any

from pymongo import UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

_SCHEDULES_COLLECTION = "workflow_schedules"
_DEFINITIONS_COLLECTION = "workflow_definitions"
_BATCH_SIZE = 500


async def _flush_version_batch(
    db: AsyncDatabase[dict[str, Any]],
    batch: list[dict[str, Any]],
) -> tuple[int, int, int]:
    """Resolve workflow versions for one batch of schedules and CAS-update them.

    Returns ``(matched, modified, skipped_missing_workflow)``.
    """
    workflow_ids = list(
        {doc["workflow_definition_id"] for doc in batch if doc.get("workflow_definition_id") is not None}
    )
    version_by_workflow_id: dict[Any, int] = {}
    if workflow_ids:
        cursor = db[_DEFINITIONS_COLLECTION].find(
            {"_id": {"$in": workflow_ids}},
            {"_id": 1, "version": 1},
        )
        async for defn in cursor:
            version = defn.get("version")
            if isinstance(version, int) and version >= 1:
                version_by_workflow_id[defn["_id"]] = version

    operations: list[UpdateOne] = []
    skipped_missing = 0
    for schedule in batch:
        wf_id = schedule.get("workflow_definition_id")
        version = version_by_workflow_id.get(wf_id)
        if version is None:
            skipped_missing += 1
            continue
        operations.append(
            UpdateOne(
                {"_id": schedule["_id"], "workflow_version": {"$exists": False}},
                {"$set": {"workflow_version": version}},
            )
        )

    if not operations:
        return 0, 0, skipped_missing

    result = await db[_SCHEDULES_COLLECTION].bulk_write(operations, ordered=False)
    return result.matched_count, result.modified_count, skipped_missing


async def up(db: AsyncDatabase[dict[str, Any]]) -> None:
    """Backfill ``run_as_user_id`` and ``workflow_version`` on unmigrated schedules."""
    schedules = db[_SCHEDULES_COLLECTION]

    run_as_result = await schedules.update_many(
        {"run_as_user_id": {"$exists": False}},
        [{"$set": {"run_as_user_id": "$created_by"}}],
    )
    logger.info(
        "backfilled workflow_schedules.run_as_user_id: matched=%d modified=%d",
        run_as_result.matched_count,
        run_as_result.modified_count,
    )

    total_matched = 0
    total_modified = 0
    total_skipped = 0
    batch: list[dict[str, Any]] = []

    cursor = schedules.find(
        {"workflow_version": {"$exists": False}},
        {"_id": 1, "workflow_definition_id": 1},
    )
    async for doc in cursor:
        batch.append(doc)
        if len(batch) >= _BATCH_SIZE:
            matched, modified, skipped = await _flush_version_batch(db, batch)
            total_matched += matched
            total_modified += modified
            total_skipped += skipped
            batch.clear()
            await asyncio.sleep(0)

    if batch:
        matched, modified, skipped = await _flush_version_batch(db, batch)
        total_matched += matched
        total_modified += modified
        total_skipped += skipped

    logger.info(
        "backfilled workflow_schedules.workflow_version: matched=%d modified=%d skipped_missing_workflow=%d",
        total_matched,
        total_modified,
        total_skipped,
    )

"""Shared workflow version resolution for manual runs, schedules, and API previews."""

from __future__ import annotations

from typing import Any, NamedTuple

from beanie import PydanticObjectId
from pymongo.asynchronous.client_session import AsyncClientSession

from registry_pkgs.models import WorkflowDefinition, WorkflowVersion
from registry_pkgs.workflows.runner import definition_from_snapshot


class PreparedWorkflowRunDefinition(NamedTuple):
    """Validated definition and snapshot selected for a workflow run."""

    workflow_id: PydanticObjectId
    definition: WorkflowDefinition
    snapshot: dict[str, Any]
    version: int


class WorkflowVersionNotFoundError(ValueError):
    """Raised when a requested workflow version does not exist."""


async def resolve_workflow_version(
    workflow: WorkflowDefinition,
    version: int,
    *,
    session: AsyncClientSession | None = None,
) -> PreparedWorkflowRunDefinition:
    """Resolve ``version`` of ``workflow`` from either the live doc or ``WorkflowVersion`` history.

    Returns the live document when ``version == workflow.version``. Otherwise loads the archived
    ``WorkflowVersion`` snapshot, reconstructs a ``WorkflowDefinition`` in memory, and sets its
    ``id`` to ``workflow.id`` and ``version`` to ``version``, overriding any values embedded in the
    snapshot so callers (e.g. workflow ACL checks) always target ``workflow``. Raises
    :class:`WorkflowVersionNotFoundError` when no matching row exists.
    """
    if version == workflow.version:
        return PreparedWorkflowRunDefinition(
            workflow_id=workflow.id,
            definition=workflow,
            snapshot=workflow.model_dump(mode="json"),
            version=workflow.version,
        )

    find_kwargs: dict[str, Any] = {}
    if session is not None:
        find_kwargs["session"] = session
    workflow_version = await WorkflowVersion.find_one(
        {"workflow_id": workflow.id, "version": version},
        **find_kwargs,
    )
    if workflow_version is None:
        raise WorkflowVersionNotFoundError(f"Workflow {workflow.id} version {version} not found")

    snapshot = workflow_version.definition
    definition = definition_from_snapshot(snapshot)
    definition.id = workflow.id
    definition.version = version
    return PreparedWorkflowRunDefinition(
        workflow_id=workflow.id,
        definition=definition,
        snapshot=snapshot,
        version=version,
    )

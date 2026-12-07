"""
Workflow Service - Business logic for Workflow Management API

This service handles all workflow-related operations using MongoDB and Beanie ODM.
"""

import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import Any, NamedTuple
from uuid import uuid4

from beanie import PydanticObjectId
from bson.errors import InvalidId
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.errors import DuplicateKeyError, PyMongoError

from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.database.leased_job import Lease
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models.a2a_agent import A2AAgent
from registry_pkgs.models.enums import ModelSourceMode, WorkflowNodeType, WorkflowRunStatus
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.models.model_source import ModelSource
from registry_pkgs.models.workflow import (
    HumanReviewSpec,
    LoopConfig,
    NodeRun,
    RouterChoice,
    StepConfig,
    UserInputField,
    WorkflowCanvas,
    WorkflowDefinition,
    WorkflowNode,
    WorkflowNodePosition,
    WorkflowRun,
    WorkflowSchedule,
    WorkflowVersion,
)
from registry_pkgs.workflows.compiler import flatten_workflow_nodes
from registry_pkgs.workflows.persistence import AGNO_RUNS_COLLECTION, AGNO_SESSION_COLLECTION
from registry_pkgs.workflows.run_lease import workflow_run_lease_repository
from registry_pkgs.workflows.runner import definition_from_snapshot
from registry_pkgs.workflows.types import BUILTIN_EXECUTOR_KEYS

from ..schemas.errors import is_transient_transaction_error
from ..schemas.workflow_api_schemas import WorkflowCreateRequest, WorkflowUpdateRequest
from ..services.access_control_service import ACLService

logger = logging.getLogger(__name__)


class ExecutorRefResolution(NamedTuple):
    mcp_server_ids: dict[str, PydanticObjectId]
    agent_ids: dict[str, PydanticObjectId]


class WorkflowRunStats(NamedTuple):
    run_count: int
    last_run_at: datetime | None


class PreparedWorkflowRunDefinition(NamedTuple):
    """Validated definition and snapshot selected for a workflow run."""

    workflow_id: PydanticObjectId
    definition: WorkflowDefinition
    snapshot: dict[str, Any]
    version: int


def _convert_human_review(api_human_review: Any) -> HumanReviewSpec | None:
    """Translate the ``humanReview`` API input into the embedded ``HumanReviewSpec``.

    Returns ``None`` when no HITL is configured on this node.  Per-node-type
    field-compatibility validation runs inside ``WorkflowNode._validate_shape``.
    """
    if not api_human_review:
        return None
    hr = api_human_review
    return HumanReviewSpec(
        requires_confirmation=hr.requiresConfirmation,
        confirmation_message=hr.confirmationMessage,
        requires_user_input=hr.requiresUserInput,
        user_input_message=hr.userInputMessage,
        user_input_schema=(
            [
                UserInputField(
                    name=f.name,
                    field_type=f.fieldType,
                    description=f.description,
                    required=f.required,
                    default_value=f.defaultValue,
                )
                for f in hr.userInputSchema
            ]
            if hr.userInputSchema
            else None
        ),
        requires_output_review=hr.requiresOutputReview,
        output_review_message=hr.outputReviewMessage,
        requires_iteration_review=hr.requiresIterationReview,
        iteration_review_message=hr.iterationReviewMessage,
        on_reject=hr.onReject,
        timeout_seconds=hr.timeoutSeconds,
        on_timeout=hr.onTimeout,
    )


class WorkflowService:
    """Service for Workflow operations"""

    def __init__(self, acl_service: ACLService) -> None:
        self._acl_service = acl_service

    @staticmethod
    def _checksum(definition_json: str) -> str:
        """Return the sha256 hex digest of a definition's JSON serialization."""
        return hashlib.sha256(definition_json.encode("utf-8")).hexdigest()

    @staticmethod
    def _collect_executor_refs(nodes: list[WorkflowNode]) -> tuple[set[str], set[str]]:
        """Return (executor_keys, pool_paths) referenced in the node tree, builtins excluded."""
        executor_keys: set[str] = set()
        pool_paths: set[str] = set()
        for node in flatten_workflow_nodes(nodes):
            if node.node_type != WorkflowNodeType.STEP:
                continue
            if node.executor_key:
                executor_keys.add(node.executor_key.lstrip("/"))
            if node.a2a_pool:
                pool_paths.update(path.lstrip("/") for path in node.a2a_pool)
        executor_keys -= BUILTIN_EXECUTOR_KEYS
        return executor_keys, pool_paths

    async def _validate_executor_refs(
        self,
        nodes: list[WorkflowNode],
        session: AsyncClientSession | None = None,
    ) -> ExecutorRefResolution:
        """Ensure executor references resolve and return their document IDs."""
        await self._validate_model_source_refs(nodes, session=session)
        executor_keys, pool_paths = self._collect_executor_refs(nodes)

        mcp_server_ids: dict[str, PydanticObjectId] = {}
        if executor_keys:
            mcp_servers = await ExtendedMCPServer.find(
                {"serverName": {"$in": sorted(executor_keys)}, "config.enabled": True},
                session=session,
            ).to_list()
            mcp_server_ids = {server.serverName: server.id for server in mcp_servers}

        unmatched_executor_keys = executor_keys - mcp_server_ids.keys()
        agent_ids: dict[str, PydanticObjectId] = {}
        if unmatched_executor_keys:
            a2a_agents = await A2AAgent.find(
                {"path": {"$in": sorted(unmatched_executor_keys)}, "config.enabled": True},
                session=session,
            ).to_list()
            agent_ids = {agent.path: agent.id for agent in a2a_agents}

        unknown_executor_keys = unmatched_executor_keys - agent_ids.keys()
        if unknown_executor_keys:
            key = sorted(unknown_executor_keys)[0]
            msg = f"Unknown executor key: {key!r}"
            logger.warning(msg)
            raise HTTPException(status_code=400, detail=msg)

        self._warn_ignored_model_overrides(nodes, direct_agent_paths=set(agent_ids))

        if pool_paths:
            pool_agents = await A2AAgent.find(
                {"path": {"$in": sorted(pool_paths)}, "config.enabled": True},
                session=session,
            ).to_list()
            agent_ids.update({agent.path: agent.id for agent in pool_agents})
            unknown_pool_paths = pool_paths - agent_ids.keys()
            if unknown_pool_paths:
                path = sorted(unknown_pool_paths)[0]
                msg = f"Unknown a2aPool agent path: {path!r}"
                logger.warning(msg)
                raise HTTPException(status_code=400, detail=msg)

        return ExecutorRefResolution(mcp_server_ids=mcp_server_ids, agent_ids=agent_ids)

    @staticmethod
    def _warn_ignored_model_overrides(nodes: list[WorkflowNode], direct_agent_paths: set[str]) -> None:
        """Warn about a model override on a direct A2A step node, where it is ignored at runtime.

        A direct A2A agent runs its own model server-side, so the registry builds no LLM for it.
        The override is kept as-is; the warning makes the no-op traceable.
        """
        for node in flatten_workflow_nodes(nodes):
            if node.model_source_id and node.executor_key and node.executor_key.lstrip("/") in direct_agent_paths:
                logger.warning(
                    "Node %r sets modelSourceId=%s but its executor %r is a direct A2A agent, which runs no "
                    "registry-side LLM; the model selection is ignored.",
                    node.name,
                    node.model_source_id,
                    node.executor_key,
                )

    @staticmethod
    async def _validate_model_source_refs(
        nodes: list[WorkflowNode],
        session: AsyncClientSession | None = None,
    ) -> None:
        """Require every node model override to reference an active chat ModelSource."""
        source_ids = {node.model_source_id for node in flatten_workflow_nodes(nodes) if node.model_source_id}
        if not source_ids:
            return

        object_ids: dict[str, PydanticObjectId] = {}
        for source_id in sorted(source_ids):
            try:
                object_ids[source_id] = PydanticObjectId(source_id)
            except (InvalidId, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"Unknown model source: {source_id!r}") from exc

        sources = await ModelSource.find(
            {"_id": {"$in": list(object_ids.values())}},
            session=session,
        ).to_list()
        sources_by_id = {source.id: source for source in sources}
        for source_id in sorted(source_ids):
            source = sources_by_id.get(object_ids[source_id])
            if source is None or source.deletedAt is not None:
                raise HTTPException(status_code=400, detail=f"Unknown model source: {source_id!r}")
            if source.mode != ModelSourceMode.CHAT:
                raise HTTPException(status_code=400, detail=f"Model source {source_id!r} must have mode 'chat'")

    async def _check_view_permissions(
        self,
        keys: set[str],
        id_map: dict[str, PydanticObjectId],
        resource_type: str,
        user_id: PydanticObjectId,
        session: AsyncClientSession | None,
    ) -> list[str]:
        """Return denied keys for a batch VIEW check. Raises 503 on DB failure."""
        if not keys:
            return []
        try:
            perms = await self._acl_service.get_user_permissions_for_resources(
                user_id=user_id,
                resource_type=resource_type,
                resource_ids=[id_map[k] for k in keys],
                session=session,
            )
        except RuntimeError as e:
            raise HTTPException(
                status_code=503,
                detail="Permission check temporarily unavailable. Please try again later.",
            ) from e
        return [k for k in keys if not perms[id_map[k]].VIEW]

    async def _authorize_executor_refs(
        self,
        user_id: PydanticObjectId,
        resolution: ExecutorRefResolution,
        previous_keys: set[str] | None = None,
        session: AsyncClientSession | None = None,
    ) -> None:
        """Raise 403 if user lacks VIEW on any newly-referenced executor.

        When *previous_keys* is supplied (update path), only the delta —
        keys present in *resolution* but absent from *previous_keys* — is
        checked.  This avoids re-authorising executors that already existed
        in the workflow before the edit.
        """
        mcp_keys = set(resolution.mcp_server_ids)
        agent_keys = set(resolution.agent_ids)

        if previous_keys is not None:
            mcp_keys -= previous_keys
            agent_keys -= previous_keys

        if not mcp_keys and not agent_keys:
            return

        denied = await self._check_view_permissions(
            mcp_keys,
            resolution.mcp_server_ids,
            RegistryResourceType.MCP_SERVER.value,
            user_id,
            session,
        )
        denied += await self._check_view_permissions(
            agent_keys,
            resolution.agent_ids,
            RegistryResourceType.REMOTE_AGENT.value,
            user_id,
            session,
        )

        if denied:
            key = sorted(denied)[0]
            raise HTTPException(
                status_code=403,
                detail=f"You do not have VIEW permission on executor: {key!r}",
            )

    async def list_workflows(
        self,
        query: str | None = None,
        page: int = 1,
        per_page: int = 20,
        accessible_workflow_ids: list[str] | None = None,
    ) -> tuple[list[WorkflowDefinition], int]:
        """
        List workflows with optional filtering and pagination.

        Args:
            query: Free-text search across workflow name, description
            page: Page number (validated by router)
            per_page: Items per page (validated by router)
            accessible_workflow_ids: When provided, restrict results to these workflow IDs
                (ACL VIEW filter). An empty list yields no results.

        Returns:
            Tuple of (workflows list, total count)
        """
        try:
            # Build query filters
            filters: dict[str, Any] = {}

            # Restrict to ACL-accessible workflows
            if accessible_workflow_ids is not None:
                filters["_id"] = {"$in": [PydanticObjectId(wid) for wid in accessible_workflow_ids]}

            # Free-text search
            if query:
                search_pattern = {"$regex": re.escape(query), "$options": "i"}
                filters["$or"] = [
                    {"name": search_pattern},
                    {"description": search_pattern},
                ]

            # Get total count
            total = await WorkflowDefinition.find(filters).count()

            # Get paginated results
            skip = (page - 1) * per_page
            workflows = await WorkflowDefinition.find(filters).sort("-created_at").skip(skip).limit(per_page).to_list()

            logger.info(f"Listed {len(workflows)} workflows (total: {total}, page: {page}, per_page: {per_page})")
            return workflows, total

        except Exception:
            logger.exception("Error listing workflows")
            raise

    async def get_run_stats(
        self,
        workflow_ids: list[PydanticObjectId],
    ) -> dict[PydanticObjectId, WorkflowRunStats]:
        """Compute each workflow's run count and latest start time in one query.

        ``started_at`` is used because every run has it from creation, whereas
        ``finished_at`` is null while a run is pending, active, or paused.
        """
        stats = {workflow_id: WorkflowRunStats(run_count=0, last_run_at=None) for workflow_id in workflow_ids}
        if not workflow_ids:
            return stats

        pipeline = [
            {"$match": {"workflow_definition_id": {"$in": workflow_ids}}},
            {
                "$group": {
                    "_id": "$workflow_definition_id",
                    "runCount": {"$sum": 1},
                    "lastRunAt": {"$max": "$started_at"},
                }
            },
        ]
        results = await WorkflowRun.aggregate(pipeline).to_list()
        for result in results:
            stats[result["_id"]] = WorkflowRunStats(
                run_count=result["runCount"],
                last_run_at=result["lastRunAt"],
            )
        return stats

    async def get_workflow_by_id(
        self,
        workflow_id: str,
        session: AsyncClientSession | None = None,
    ) -> WorkflowDefinition:
        """
        Get workflow by ID.

        Args:
            workflow_id: Workflow ID

        Returns:
            WorkflowDefinition document

        Raises:
            ValueError: If workflow not found or invalid ID
        """
        try:
            try:
                workflow_oid = PydanticObjectId(workflow_id)
            except Exception as exc:
                raise ValueError(f"Invalid workflow ID: {workflow_id}") from exc

            workflow = await WorkflowDefinition.get(workflow_oid, session=session)
            if not workflow:
                raise ValueError(f"Workflow {workflow_id} not found")

            logger.info(f"Retrieved workflow {workflow_id}: {workflow.name}")
            return workflow

        except ValueError:
            raise
        except Exception:
            logger.exception("Error getting workflow %s", workflow_id)
            raise

    async def create_workflow(
        self,
        data: WorkflowCreateRequest,
        user_id: PydanticObjectId,
        session: AsyncClientSession | None = None,
    ) -> WorkflowDefinition:
        """
        Create a new workflow.

        Args:
            data: Workflow creation request

        Returns:
            Created WorkflowDefinition document

        Raises:
            ValueError: If validation fails
        """
        try:
            # Convert API nodes to model nodes
            nodes = [self._convert_api_node_to_model(node) for node in data.nodes]

            # Create workflow definition — construction triggers model validators including
            # cross-node reference checks (_validate_referenced_node_names_exist) BEFORE
            # the more expensive executor-key DB lookup.
            # Always set enabled to False during creation (regardless of frontend input)
            workflow = WorkflowDefinition(
                name=data.name,
                description=data.description,
                canvas=self._convert_api_canvas_to_model(data.canvas),
                nodes=nodes,
                enabled=False,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )

            resolution = await self._validate_executor_refs(nodes, session=session)
            await self._authorize_executor_refs(user_id, resolution, session=session)

            # Save to database (this will trigger Pydantic validation)
            await workflow.insert(session=session)

            logger.info(f"Created workflow {workflow.id}: {workflow.name} (enabled: False)")
            return workflow

        except ValueError as e:
            logger.error(f"Validation error creating workflow: {e}")
            raise
        except HTTPException:
            raise
        except Exception:
            logger.exception("Error creating workflow")
            raise

    async def update_workflow(
        self,
        workflow_id: str,
        data: WorkflowUpdateRequest,
        user_id: PydanticObjectId,
        session: AsyncClientSession | None = None,
    ) -> WorkflowDefinition:
        """
        Update an existing workflow.

        Args:
            workflow_id: Workflow ID
            data: Workflow update request

        Returns:
            Updated WorkflowDefinition document

        Raises:
            ValueError: If workflow not found or validation fails.
            HTTPException(409): If the workflow was modified concurrently.
        """
        try:
            # Get existing workflow
            workflow = await self.get_workflow_by_id(workflow_id, session=session)

            # Capture the current version's definition for history BEFORE mutating it.
            previous_version = workflow.version
            previous_definition = workflow.model_dump(mode="json")
            previous_checksum = self._checksum(workflow.model_dump_json())
            previous_updated_at = workflow.updated_at

            # Build and validate the update FIRST. Node conversion runs the model-level
            # shape validators, so an invalid update raises here — before anything is
            # written — and can never leave an orphan/duplicate version-history row.
            now = datetime.now(UTC)
            update_fields: dict[str, Any] = {
                "version": previous_version + 1,
                "updated_at": now,
            }

            if data.name is not None:
                update_fields["name"] = data.name

            if data.description is not None:
                update_fields["description"] = data.description

            if data.canvas is not None:
                update_fields["canvas"] = self._convert_api_canvas_to_model(data.canvas).model_dump(mode="json")

            if data.nodes is not None:
                nodes = [self._convert_api_node_to_model(node) for node in data.nodes]
                # Trigger cross-node reference validation (e.g. referenced_node_names must
                # match existing node names) before the executor-key DB lookup.
                WorkflowDefinition(name=workflow.name, nodes=nodes)
                resolution = await self._validate_executor_refs(nodes, session=session)

                old_keys, old_pools = self._collect_executor_refs(workflow.nodes)
                await self._authorize_executor_refs(
                    user_id, resolution, previous_keys=old_keys | old_pools, session=session
                )

                update_fields["nodes"] = [node.model_dump(mode="json") for node in nodes]

            if data.enabled is not None:
                update_fields["enabled"] = data.enabled

            collection = MongoDB.get_database().get_collection(WorkflowDefinition.get_settings().name)

            updated_doc = await collection.find_one_and_update(
                {"_id": workflow.id, "version": previous_version},
                {"$set": update_fields},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if updated_doc is None:
                raise HTTPException(
                    status_code=409,
                    detail="Workflow was modified concurrently; re-fetch and retry",
                )

            # Archive the prior definition atomically with the bump.  The unique
            # (workflow_id, version) index is the backstop: a racing archive of the
            # same version raises DuplicateKeyError → 409.
            try:
                await WorkflowVersion(
                    workflow_id=workflow.id,
                    version=previous_version,
                    definition=previous_definition,
                    checksum=previous_checksum,
                    created_at=previous_updated_at,
                ).insert(session=session)
            except DuplicateKeyError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="Workflow version already archived; concurrent update detected",
                ) from exc

            # Cascade-disable schedules when the update flips enabled from True → False
            disabling = data.enabled is False and workflow.enabled is True
            if disabling:
                await self._cascade_disable_schedules(workflow.id, session=session)

            logger.info(f"Updated workflow {workflow_id}: version {previous_version} → {update_fields['version']}")
            return await WorkflowDefinition.get(workflow.id, session=session)

        except (ValueError, HTTPException):
            raise
        except Exception:
            logger.exception("Error updating workflow %s", workflow_id)
            raise

    async def list_versions(self, workflow_id: str) -> list[dict[str, Any]]:
        """
        List all versions of a workflow (history + current), oldest first.

        Returns:
            List of {version, created_at, checksum} dicts.

        Raises:
            ValueError: If workflow not found.
        """
        try:
            workflow = await self.get_workflow_by_id(workflow_id)

            history = await WorkflowVersion.find({"workflow_id": workflow.id}).sort("version").to_list()
            versions: list[dict[str, Any]] = [
                {"version": v.version, "created_at": v.created_at, "checksum": v.checksum} for v in history
            ]

            # Append the current (latest) version, which is not in the history collection.
            versions.append(
                {
                    "version": workflow.version,
                    "created_at": workflow.updated_at,
                    "checksum": self._checksum(workflow.model_dump_json()),
                }
            )
            return versions

        except ValueError:
            raise
        except Exception:
            logger.exception("Error listing versions for workflow %s", workflow_id)
            raise

    async def delete_workflow(self, workflow_id: str) -> None:
        """
        Delete a workflow and all associated runs.

        Args:
            workflow_id: Workflow ID

        Raises:
            ValueError: If workflow not found
        """
        try:
            # Get existing workflow
            workflow = await self.get_workflow_by_id(workflow_id)

            # Delete all associated workflow runs
            runs = await WorkflowRun.find(WorkflowRun.workflow_definition_id == workflow.id).to_list()
            run_ids = [run.id for run in runs]

            # Delete all node runs for these workflow runs and the workflow runs themselves
            if run_ids:
                await NodeRun.find({"workflow_run_id": {"$in": run_ids}}).delete()
                logger.info(f"Deleted node runs for {len(run_ids)} workflow runs")

                # agno persists per-run state (HumanReview pauses, step outputs) keyed
                # by ``session_id == str(run.id)`` — clean it up so we don't leave
                # orphan documents (and user input data) behind.
                session_ids = [str(rid) for rid in run_ids]
                db = MongoDB.get_database()
                result = await db.get_collection(AGNO_SESSION_COLLECTION).delete_many(
                    {"session_id": {"$in": session_ids}}
                )
                logger.info(f"Deleted {result.deleted_count} agno_workflow_sessions for workflow {workflow_id}")
                # agno 3 stores each run (including HITL user input) as its own
                # document in the sibling runs collection; delete those too.
                runs_result = await db.get_collection(AGNO_RUNS_COLLECTION).delete_many(
                    {"session_id": {"$in": session_ids}}
                )
                logger.info(
                    f"Deleted {runs_result.deleted_count} agno_workflow_sessions_runs for workflow {workflow_id}"
                )

                await WorkflowRun.find({"_id": {"$in": run_ids}}).delete()
                logger.info(f"Deleted {len(run_ids)} workflow runs and their node runs for workflow {workflow_id}")

            # Delete version history
            await WorkflowVersion.find({"workflow_id": workflow.id}).delete()

            schedule_filter = {"workflow_definition_id": workflow.id}
            schedules = await WorkflowSchedule.find(schedule_filter).to_list()
            for schedule in schedules:
                await self._acl_service.delete_acl_entries_for_resource(
                    resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
                    resource_id=schedule.id,
                )
            if schedules:
                await WorkflowSchedule.find(schedule_filter).delete()
                logger.info("Deleted %d schedules for workflow %s", len(schedules), workflow_id)

            # Delete the workflow
            await workflow.delete()

            logger.info(f"Deleted workflow {workflow_id}: {workflow.name}")

        except ValueError:
            raise
        except Exception:
            logger.exception("Error deleting workflow %s", workflow_id)
            raise

    async def toggle_workflow_status(
        self,
        workflow_id: str,
        enabled: bool,
    ) -> WorkflowDefinition:
        """
        Toggle workflow enabled/disabled status.

        Args:
            workflow_id: Workflow ID
            enabled: Enable (True) or disable (False)

        Returns:
            Updated WorkflowDefinition document

        Raises:
            ValueError: If workflow not found
        """
        try:
            workflow = await self.get_workflow_by_id(workflow_id)
            if workflow.enabled == enabled:
                return workflow
            loaded_version = workflow.version
            workflow.enabled = enabled
            workflow.updated_at = datetime.now(UTC)

            if not enabled:
                async with MongoDB.get_client().start_session() as session:
                    async with await session.start_transaction():
                        written = await guarded_set(
                            workflow,
                            fields={"enabled", "updated_at"},
                            expected={"version": loaded_version},
                            session=session,
                        )
                        if not written:
                            raise ConcurrentModificationException(
                                "Workflow was modified or deleted concurrently; reload and retry"
                            )
                        await self._cascade_disable_schedules(workflow.id, session=session)
            else:
                written = await guarded_set(
                    workflow,
                    fields={"enabled", "updated_at"},
                    expected={"version": loaded_version},
                    session=None,
                )
                if not written:
                    raise ConcurrentModificationException(
                        "Workflow was modified or deleted concurrently; reload and retry"
                    )

            logger.info(f"Toggled workflow {workflow.name} (ID: {workflow.id}) enabled to {enabled}")
            return workflow

        except ValueError:
            raise
        except ConcurrentModificationException:
            raise
        except PyMongoError as exc:
            # A write conflict in the disable transaction is an expected race; the route maps it to 409.
            if not is_transient_transaction_error(exc):
                logger.exception("Error toggling workflow %s", workflow_id)
            raise
        except Exception:
            logger.exception("Error toggling workflow %s", workflow_id)
            raise

    @staticmethod
    async def _cascade_disable_schedules(
        workflow_id: PydanticObjectId,
        session: AsyncClientSession | None = None,
    ) -> None:
        """Bulk-disable all enabled schedules for a workflow, clearing lease fields.

        Uses the raw pymongo collection so the result is a concrete ``UpdateResult`` with a
        reliable ``modified_count`` (Beanie's ``find().update_many()`` awaits to a union type).
        """
        result = await WorkflowSchedule.get_pymongo_collection().update_many(
            {"workflow_definition_id": workflow_id, "enabled": True},
            {
                "$set": {
                    "enabled": False,
                    "next_run_at": None,
                    "locked_until": None,
                    "lease_token": None,
                    "updated_at": datetime.now(UTC),
                }
            },
            session=session,
        )
        if result.modified_count > 0:
            logger.info("Cascade-disabled %d schedule(s) for workflow %s", result.modified_count, workflow_id)

    async def trigger_workflow_run(
        self,
        workflow_id: str,
        trigger_source: str | None = None,
        initial_input: dict[str, Any] | None = None,
        parent_run_id: str | None = None,
        resolved_dependencies: list[dict[str, Any]] | None = None,
        version: int | None = None,
        triggering_user_id: str | None = None,
        triggering_username: str | None = None,
        triggering_scopes: list[str] | None = None,
        triggering_client_id: str | None = None,
        prepared_definition: PreparedWorkflowRunDefinition | None = None,
        lease: Lease | None = None,
    ) -> WorkflowRun:
        """
        Trigger a workflow run (async execution).

        Note: This method creates the WorkflowRun record with PENDING status.
        The actual execution should be handled by a background task/worker.

        Args:
            workflow_id: Workflow ID
            trigger_source: Source that triggered the run
            initial_input: Initial input data
            parent_run_id: Parent run ID for retry
            resolved_dependencies: Dependency resolution for retry
            version: Workflow version to run; defaults to the latest version when omitted
            prepared_definition: Previously validated definition selected for this run. When
                provided, its snapshot is reused instead of resolving the workflow again.
            lease: When provided, the run is inserted already leased (its ``id`` is the lease's
                pre-allocated ``doc_id`` and the lease fields are stamped) so it is never unowned.
                The API route always passes one; script callers may omit it (inserted unleased).

        Returns:
            Created WorkflowRun document (status=PENDING)

        Raises:
            ValueError: If workflow not found or validation fails
        """
        try:
            prepared = prepared_definition
            if prepared is None:
                workflow = await self.get_workflow_by_id(workflow_id)
                prepared = await self.prepare_workflow_run_definition(workflow, version)
            elif str(prepared.workflow_id) != workflow_id:
                raise ValueError(
                    f"Prepared workflow {prepared.workflow_id} does not match requested workflow {workflow_id}"
                )
            elif version is not None and prepared.version != version:
                raise ValueError(
                    f"Prepared workflow version {prepared.version} does not match requested version {version}"
                )

            # Convert resolved_dependencies if provided
            from registry_pkgs.models.workflow import ResolvedDependency

            resolved_deps = []
            if resolved_dependencies:
                for dep in resolved_dependencies:
                    resolved_deps.append(
                        ResolvedDependency(
                            node_id=dep["nodeId"],
                            resolution=dep["resolution"],
                            source_node_run_id=(
                                PydanticObjectId(dep["sourceNodeRunId"]) if dep.get("sourceNodeRunId") else None
                            ),
                        )
                    )

            # Insert already leased when a lease is supplied, so a PENDING run is never unowned.
            lease_kwargs: dict[str, Any] = {}
            if lease is not None:
                lease_kwargs["id"] = lease.doc_id
                lease_kwargs.update(workflow_run_lease_repository.insert_fields(lease))

            # Create workflow run
            run = WorkflowRun(
                workflow_definition_id=prepared.workflow_id,
                workflow_version=prepared.version,
                status=WorkflowRunStatus.PENDING,
                trigger_source=trigger_source,
                started_at=datetime.now(UTC),
                initial_input=initial_input,
                definition_snapshot=prepared.snapshot,
                parent_run_id=PydanticObjectId(parent_run_id) if parent_run_id else None,
                resolved_dependencies=resolved_deps,
                triggering_user_id=triggering_user_id,
                triggering_username=triggering_username,
                triggering_scopes=triggering_scopes,
                triggering_client_id=triggering_client_id,
                **lease_kwargs,
            )

            # Save to database
            await run.insert()

            logger.info(
                f"Triggered workflow run {run.id} for workflow {workflow_id} "
                f"(source: {trigger_source}, parent: {parent_run_id})"
            )

            # TODO: Enqueue background task to execute the workflow
            # For now, the run stays in PENDING status until a worker picks it up

            return run

        except ValueError:
            raise
        except Exception:
            logger.exception("Error triggering workflow run for %s", workflow_id)
            raise

    async def prepare_workflow_run_definition(
        self,
        workflow: WorkflowDefinition,
        version: int | None,
    ) -> PreparedWorkflowRunDefinition:
        """Validate run eligibility and resolve the exact definition that will execute."""
        if not workflow.enabled:
            raise ValueError(
                f"Workflow '{workflow.name}' is disabled. Please enable the workflow before triggering a run."
            )

        if version is None or version == workflow.version:
            snapshot = workflow.model_dump(mode="json")
            return PreparedWorkflowRunDefinition(
                workflow_id=workflow.id,
                definition=workflow,
                snapshot=snapshot,
                version=workflow.version,
            )

        workflow_version = await WorkflowVersion.find_one({"workflow_id": workflow.id, "version": version})
        if workflow_version is None:
            raise ValueError(f"Workflow {workflow.id} version {version} not found")

        snapshot = workflow_version.definition
        definition = definition_from_snapshot(snapshot)
        if definition.id is None:
            definition.id = workflow.id
        return PreparedWorkflowRunDefinition(
            workflow_id=workflow.id,
            definition=definition,
            snapshot=snapshot,
            version=version,
        )

    async def list_workflow_runs(
        self,
        workflow_id: str,
        status: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[tuple[WorkflowRun, list[NodeRun]]], int]:
        """
        List workflow runs with optional filtering and pagination.

        Args:
            workflow_id: Workflow ID
            status: Filter by run status (pending, running, paused, completed, failed, cancelled)
            page: Page number
            per_page: Items per page

        Returns:
            Tuple of ((run, node runs) list, total count)

        Raises:
            ValueError: If workflow not found
        """
        try:
            # Verify workflow exists
            workflow = await self.get_workflow_by_id(workflow_id)

            # Build query filters
            filters: dict[str, Any] = {"workflow_definition_id": workflow.id}

            # Filter by status
            if status:
                filters["status"] = status

            # Get total count
            total = await WorkflowRun.find(filters).count()

            # Get paginated results
            skip = (page - 1) * per_page
            runs = await WorkflowRun.find(filters).sort("-started_at").skip(skip).limit(per_page).to_list()
            run_ids = [run.id for run in runs]
            node_runs_by_run_id: dict[str, list[NodeRun]] = {str(run_id): [] for run_id in run_ids}

            if run_ids:
                node_runs = await NodeRun.find({"workflow_run_id": {"$in": run_ids}}).sort("started_at").to_list()
                for node_run in node_runs:
                    node_runs_by_run_id.setdefault(str(node_run.workflow_run_id), []).append(node_run)

            runs_with_nodes = [(run, node_runs_by_run_id.get(str(run.id), [])) for run in runs]

            logger.info(
                f"Listed {len(runs)} workflow runs for {workflow_id} (total: {total}, page: {page}, status: {status})"
            )
            return runs_with_nodes, total

        except ValueError:
            raise
        except Exception:
            logger.exception("Error listing workflow runs for %s", workflow_id)
            raise

    async def list_child_runs(
        self,
        workflow_id: str,
        parent_run_id: str,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[tuple[WorkflowRun, list[NodeRun]]], int]:
        """List child runs spawned from a given parent run (rerun / replay / retry).

        Args:
            workflow_id:    Parent workflow ID (used to verify ownership).
            parent_run_id:  The source WorkflowRun whose children we want.
            page:           Page number (1-based).
            per_page:       Items per page.

        Returns:
            Tuple of ((run, node_runs) list, total count).

        Raises:
            ValueError: If workflow or parent run not found.
        """
        try:
            workflow = await self.get_workflow_by_id(workflow_id)
            try:
                parent_oid = PydanticObjectId(parent_run_id)
            except Exception as exc:
                raise ValueError(f"Invalid run ID: {parent_run_id!r}") from exc

            parent_run = await WorkflowRun.find_one(
                WorkflowRun.id == parent_oid,
                WorkflowRun.workflow_definition_id == workflow.id,
            )
            if parent_run is None:
                raise ValueError(f"Run {parent_run_id!r} not found in workflow {workflow_id!r}")

            filters: dict[str, Any] = {
                "workflow_definition_id": workflow.id,
                "parent_run_id": parent_oid,
            }
            total = await WorkflowRun.find(filters).count()
            skip = (page - 1) * per_page
            runs = await WorkflowRun.find(filters).sort("-started_at").skip(skip).limit(per_page).to_list()
            run_ids = [run.id for run in runs]
            node_runs_by_run_id: dict[str, list[NodeRun]] = {str(run_id): [] for run_id in run_ids}
            if run_ids:
                node_runs = await NodeRun.find({"workflow_run_id": {"$in": run_ids}}).sort("started_at").to_list()
                for node_run in node_runs:
                    node_runs_by_run_id.setdefault(str(node_run.workflow_run_id), []).append(node_run)

            runs_with_nodes = [(run, node_runs_by_run_id.get(str(run.id), [])) for run in runs]
            logger.info(
                "Listed %d child run(s) for parent run %s (workflow: %s, total: %d)",
                len(runs),
                parent_run_id,
                workflow_id,
                total,
            )
            return runs_with_nodes, total

        except ValueError:
            raise
        except Exception:
            logger.exception("Error listing child runs for parent run %s", parent_run_id)
            raise

    async def _load_workflow_run(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """Load a WorkflowRun and verify it belongs to the requested workflow.

        Args:
            workflow_id: Workflow ID
            run_id: Run ID

        Returns:
            The matching WorkflowRun document.

        Raises:
            ValueError: If workflow or run not found, or run does not belong to workflow.
        """
        # Verify workflow exists
        await self.get_workflow_by_id(workflow_id)

        # Get workflow run
        run = await WorkflowRun.get(PydanticObjectId(run_id))
        if not run:
            raise ValueError(f"Workflow run {run_id} not found")

        # Verify run belongs to workflow
        if str(run.workflow_definition_id) != workflow_id:
            raise ValueError(f"Workflow run {run_id} does not belong to workflow {workflow_id}")

        return run

    async def get_workflow_run(self, workflow_id: str, run_id: str) -> tuple[WorkflowRun, list[NodeRun]]:
        """Get workflow run detail with all node runs."""
        try:
            run = await self._load_workflow_run(workflow_id, run_id)

            # Get all node runs for this workflow run
            node_runs = await NodeRun.find(NodeRun.workflow_run_id == run.id).sort("started_at").to_list()

            logger.info(f"Retrieved workflow run {run_id} with {len(node_runs)} node runs")
            return run, node_runs

        except ValueError:
            raise
        except Exception:
            logger.exception("Error getting workflow run %s", run_id)
            raise

    async def get_workflow_run_doc(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """Get a WorkflowRun document without loading its NodeRuns"""
        try:
            return await self._load_workflow_run(workflow_id, run_id)
        except ValueError:
            raise
        except Exception:
            logger.exception("Error getting workflow run doc %s", run_id)
            raise

    async def get_node_runs(self, workflow_run_id: str) -> list[NodeRun]:
        """Return all NodeRuns for a WorkflowRun, ordered by started_at ascending."""
        try:
            run_oid = PydanticObjectId(workflow_run_id)
        except Exception as exc:
            raise ValueError(f"Invalid workflow_run_id {workflow_run_id!r}") from exc
        return await NodeRun.find(NodeRun.workflow_run_id == run_oid).sort("started_at").to_list()

    async def get_node_run(self, workflow_run_id: str, node_run_id: str) -> NodeRun:
        """Return a single NodeRun by ID, verifying it belongs to the given run.

        Raises:
            ValueError: If node_run_id is invalid, not found, or belongs to a different run.
        """
        try:
            nr_oid = PydanticObjectId(node_run_id)
        except Exception as exc:
            raise ValueError(f"Invalid node_run_id {node_run_id!r}") from exc
        nr = await NodeRun.get(nr_oid)
        if nr is None:
            raise ValueError(f"NodeRun {node_run_id!r} not found")
        if str(nr.workflow_run_id) != workflow_run_id:
            raise ValueError(f"NodeRun {node_run_id!r} does not belong to run {workflow_run_id!r}")
        return nr

    def _convert_api_canvas_to_model(self, api_canvas: Any) -> WorkflowCanvas:
        """Convert API canvas input to model WorkflowCanvas."""
        return WorkflowCanvas(
            viewport={
                "x": api_canvas.viewport.x,
                "y": api_canvas.viewport.y,
                "zoom": api_canvas.viewport.zoom,
            },
        )

    def _convert_api_node_to_model(self, api_node: Any) -> WorkflowNode:
        """
        Convert API node input to model WorkflowNode (recursive).

        Args:
            api_node: WorkflowNodeInput from API

        Returns:
            WorkflowNode model instance
        """
        # Generate ID if not provided
        node_id = api_node.id if api_node.id else str(uuid4())

        # Convert loop config if provided
        loop_config = None
        if api_node.loopConfig:
            loop_config = LoopConfig(
                max_iterations=api_node.loopConfig.maxIterations,
                end_condition_cel=api_node.loopConfig.endConditionCel,
            )

        # Convert step config if provided
        step_config = None
        if api_node.stepConfig:
            step_config = StepConfig(
                max_retries=api_node.stepConfig.maxRetries,
                on_error=api_node.stepConfig.onError,
                backoff_base_seconds=api_node.stepConfig.backoffBaseSeconds,
                backoff_max_seconds=api_node.stepConfig.backoffMaxSeconds,
            )

        children = [self._convert_api_node_to_model(child) for child in api_node.children]
        true_steps = [self._convert_api_node_to_model(child) for child in api_node.trueSteps]
        false_steps = [self._convert_api_node_to_model(child) for child in api_node.falseSteps]
        choices = [
            RouterChoice(
                name=choice.name,
                steps=[self._convert_api_node_to_model(s) for s in choice.steps],
            )
            for choice in api_node.choices
        ]

        human_review = _convert_human_review(api_node.humanReview)

        return WorkflowNode(
            id=node_id,
            name=api_node.name,
            node_type=api_node.nodeType,
            executor_key=api_node.executorKey,
            a2a_pool=api_node.a2aPool,
            model_source_id=api_node.modelSourceId,
            step_config=step_config,
            config=api_node.config,
            position=WorkflowNodePosition(x=api_node.position.x, y=api_node.position.y),
            children=children,
            true_steps=true_steps,
            false_steps=false_steps,
            choices=choices,
            referenced_node_names=api_node.referencedNodeNames,
            step_objective=api_node.stepObjective,
            condition_cel=api_node.conditionCel,
            loop_config=loop_config,
            human_review=human_review,
        )

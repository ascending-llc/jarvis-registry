"""Shared run-principal ACL checks for workflow execution, resume, and scheduling."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from beanie import PydanticObjectId
from bson.errors import InvalidId

from registry_pkgs.access_control import (
    get_user_permissions_for_resources,
    resolve_group_ids_for_loaded_user,
)
from registry_pkgs.models import A2AAgent, ExtendedMCPServer, User
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.workflow import WorkflowDefinition
from registry_pkgs.workflows.compiler import flatten_workflow_nodes
from registry_pkgs.workflows.types import BUILTIN_EXECUTOR_KEYS, WorkflowConfigError

logger = logging.getLogger(__name__)

_VALID_WORKFLOW_PERMISSIONS = frozenset({"VIEW", "EDIT", "DELETE", "SHARE"})


class RunAccessDenialReason(StrEnum):
    """Structured reason a workflow run principal was denied access."""

    NO_PRINCIPAL = "no_principal"
    USER_NOT_FOUND = "user_not_found"
    WORKFLOW_PERMISSION = "workflow_permission"
    EXECUTOR = "executor"


class RunAccessDeniedError(WorkflowConfigError):
    """Raised when the run principal is not authorized to execute a workflow definition."""

    def __init__(
        self,
        message: str,
        *,
        reason: RunAccessDenialReason,
        key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.key = key


@dataclass(frozen=True)
class RunExecutorRefs:
    """Non-builtin executor references that ``WorkflowRunner._build_registry`` will resolve.

    ``pool_groups`` preserves per-node pool membership so an empty/disabled pool on one
    node cannot be masked by enabled members on a different pool node.
    """

    executor_keys: frozenset[str]
    pool_groups: tuple[tuple[str, ...], ...]

    @property
    def is_empty(self) -> bool:
        return not self.executor_keys and not self.pool_groups

    @property
    def all_pool_paths(self) -> frozenset[str]:
        return frozenset(path for group in self.pool_groups for path in group)


def collect_run_executor_refs(definition: WorkflowDefinition) -> RunExecutorRefs:
    """Collect the non-builtin executor keys and A2A pool groups a run will resolve.

    Walks ``flatten_workflow_nodes(definition.nodes)`` identically to
    ``WorkflowRunner._build_registry`` (without filtering by ``node_type == STEP``),
    so every keyed or pooled node the runtime resolves is covered.
    """
    executor_keys: set[str] = set()
    pool_groups: list[tuple[str, ...]] = []
    for node in flatten_workflow_nodes(definition.nodes):
        if node.executor_key and not node.a2a_pool:
            if node.executor_key not in BUILTIN_EXECUTOR_KEYS:
                executor_keys.add(node.executor_key)
        if node.a2a_pool:
            normalized = tuple(dict.fromkeys(path.lstrip("/") for path in node.a2a_pool))
            if normalized:
                pool_groups.append(normalized)
    return RunExecutorRefs(
        executor_keys=frozenset(executor_keys),
        pool_groups=tuple(pool_groups),
    )


async def check_run_principal_access(
    user_id: str | None,
    definition: WorkflowDefinition,
    *,
    workflow_permission: str | None = None,
    session: Any | None = None,
) -> None:
    """Verify that ``user_id`` exists and can access ``definition`` and all its executors.

    Raises:
        RunAccessDeniedError: On missing/invalid principal, missing ``User`` document,
            missing ``workflow_permission``, unresolvable/empty executor or pool, or
            missing VIEW on any resolved MCP server, direct A2A agent, or enabled
            A2A pool member.
        RuntimeError: On any underlying database or ACL lookup outage (fail-closed).
    """
    if not user_id:
        raise RunAccessDeniedError(
            "Workflow run has no principal",
            reason=RunAccessDenialReason.NO_PRINCIPAL,
        )
    try:
        user_oid = PydanticObjectId(user_id)
    except (InvalidId, TypeError, ValueError) as exc:
        raise RunAccessDeniedError(
            f"Invalid workflow run principal: {user_id!r}",
            reason=RunAccessDenialReason.NO_PRINCIPAL,
        ) from exc

    try:
        user = await User.get(user_oid, session=session)
    except Exception as exc:
        logger.exception("Failed to load User %s for workflow run access check", user_id)
        raise RuntimeError(f"Failed to load workflow run principal {user_id!r}") from exc

    if user is None:
        raise RunAccessDeniedError(
            f"Workflow run principal {user_id!r} not found",
            reason=RunAccessDenialReason.USER_NOT_FOUND,
        )

    refs = collect_run_executor_refs(definition)
    if workflow_permission is None and refs.is_empty:
        return

    try:
        group_ids = await resolve_group_ids_for_loaded_user(user, session=session)
    except Exception as exc:
        logger.exception("Failed to resolve groups for User %s during workflow run access check", user_id)
        raise RuntimeError(f"Failed to resolve groups for workflow run principal {user_id!r}") from exc

    if workflow_permission is not None:
        if workflow_permission not in _VALID_WORKFLOW_PERMISSIONS or definition.id is None:
            raise RunAccessDeniedError(
                f"Principal does not have {workflow_permission} permission on workflow",
                reason=RunAccessDenialReason.WORKFLOW_PERMISSION,
            )
        wf_perms = await get_user_permissions_for_resources(
            user_oid,
            RegistryResourceType.WORKFLOW.value,
            [definition.id],
            session=session,
            group_ids=group_ids,
        )
        if not getattr(wf_perms[definition.id], workflow_permission, False):
            raise RunAccessDeniedError(
                f"Principal does not have {workflow_permission} permission on workflow {definition.id}",
                reason=RunAccessDenialReason.WORKFLOW_PERMISSION,
            )

    if refs.is_empty:
        return

    mcp_by_key: dict[str, PydanticObjectId] = {}
    if refs.executor_keys:
        try:
            mcp_servers = await ExtendedMCPServer.find(
                {"serverName": {"$in": sorted(refs.executor_keys)}, "config.enabled": True},
                session=session,
            ).to_list()
        except Exception as exc:
            logger.exception("Failed to query MCP servers for workflow run access check")
            raise RuntimeError("Failed to look up MCP server executors") from exc
        mcp_by_key = {server.serverName: server.id for server in mcp_servers}

    remaining_keys = refs.executor_keys - mcp_by_key.keys()
    agent_paths = {key.lstrip("/") for key in remaining_keys} | set(refs.all_pool_paths)
    agent_by_path: dict[str, PydanticObjectId] = {}
    if agent_paths:
        try:
            agents = await A2AAgent.find(
                {"path": {"$in": sorted(agent_paths)}, "config.enabled": True},
                session=session,
            ).to_list()
        except Exception as exc:
            logger.exception("Failed to query A2A agents for workflow run access check")
            raise RuntimeError("Failed to look up A2A agent executors") from exc
        agent_by_path = {agent.path: agent.id for agent in agents}

    unresolved: set[str] = {key for key in remaining_keys if key.lstrip("/") not in agent_by_path}
    for pool in refs.pool_groups:
        if not any(path in agent_by_path for path in pool):
            unresolved.add(sorted(pool)[0])

    if unresolved:
        first_unresolved = sorted(unresolved)[0]
        raise RunAccessDeniedError(
            f"Executor not found or disabled: {first_unresolved!r}",
            reason=RunAccessDenialReason.EXECUTOR,
            key=first_unresolved,
        )

    denied: set[str] = set()
    if mcp_by_key:
        mcp_perms = await get_user_permissions_for_resources(
            user_oid,
            RegistryResourceType.MCP_SERVER.value,
            list(dict.fromkeys(mcp_by_key.values())),
            session=session,
            group_ids=group_ids,
        )
        denied.update(key for key, rid in mcp_by_key.items() if not mcp_perms[rid].VIEW)

    agent_key_to_id: dict[str, PydanticObjectId] = {key: agent_by_path[key.lstrip("/")] for key in remaining_keys}
    for path in refs.all_pool_paths:
        if path in agent_by_path:
            agent_key_to_id[path] = agent_by_path[path]

    if agent_key_to_id:
        agent_perms = await get_user_permissions_for_resources(
            user_oid,
            RegistryResourceType.REMOTE_AGENT.value,
            list(dict.fromkeys(agent_key_to_id.values())),
            session=session,
            group_ids=group_ids,
        )
        denied.update(key for key, rid in agent_key_to_id.items() if not agent_perms[rid].VIEW)

    if denied:
        first_denied = sorted(denied)[0]
        raise RunAccessDeniedError(
            f"You do not have VIEW permission on executor: {first_denied!r}",
            reason=RunAccessDenialReason.EXECUTOR,
            key=first_denied,
        )

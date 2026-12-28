from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from beanie import PydanticObjectId
from fastapi import HTTPException, status
from pymongo.asynchronous.client_session import AsyncClientSession

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.errors import ErrorCode, create_error_detail
from registry.schemas.workflow_schedule_schemas import ScheduleCreateRequest, ScheduleUpdateRequest
from registry.services.access_control_service import ACLService
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models import PrincipalType, ScheduleDisabledReason, User, WorkflowDefinition, WorkflowSchedule
from registry_pkgs.models.enums import RoleBits
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.workflows.run_access import RunAccessDeniedError, check_run_principal_access
from registry_pkgs.workflows.schedule_repository import WorkflowScheduleRepository
from registry_pkgs.workflows.scheduling import calculate_next_run_at, validate_schedule
from registry_pkgs.workflows.versions import (
    PreparedWorkflowRunDefinition,
    WorkflowVersionNotFoundError,
    resolve_workflow_version,
)


def _http_error(status_code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=create_error_detail(error_code, message),
    )


def _object_id(value: str, resource_name: str) -> PydanticObjectId:
    try:
        return PydanticObjectId(value)
    except Exception as exc:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.RESOURCE_NOT_FOUND,
            f"{resource_name} not found",
        ) from exc


@dataclass(frozen=True)
class ScheduleAccess:
    schedule: WorkflowSchedule
    permissions: ResourcePermissions
    run_as_username: str | None = None


class WorkflowScheduleService:
    """Manage schedule documents while preserving workflow and schedule ACL boundaries."""

    def __init__(self, acl_service: ACLService, schedule_repository: WorkflowScheduleRepository) -> None:
        self._acl_service = acl_service
        self._schedule_repository = schedule_repository

    async def create_schedule(
        self,
        workflow_id: str,
        data: ScheduleCreateRequest,
        user_id: str,
    ) -> ScheduleAccess:
        workflow_oid = _object_id(workflow_id, "Workflow")
        user_oid = _object_id(user_id, "User")
        self._validate(data.cron_expression, data.timezone)
        now = datetime.now(UTC)
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                workflow = await self._require_workflow_permission(
                    workflow_oid,
                    user_oid,
                    "EDIT",
                    session=mongo_session,
                )
                if not workflow.enabled:
                    raise _http_error(
                        status.HTTP_409_CONFLICT,
                        ErrorCode.CONFLICT,
                        "Workflow must be enabled before scheduling",
                    )
                await self._resolve_and_authorize_version(
                    workflow,
                    data.workflow_version,
                    user_id,
                    session=mongo_session,
                )
                schedule = WorkflowSchedule(
                    workflow_definition_id=workflow_oid,
                    workflow_version=data.workflow_version,
                    run_as_user_id=user_oid,
                    cron_expression=data.cron_expression,
                    timezone=data.timezone,
                    initial_input=data.initial_input,
                    enabled=False,
                    created_by=user_oid,
                    created_at=now,
                    updated_at=now,
                )
                await schedule.insert(session=mongo_session)
                await self._acl_service.grant_permission(
                    principal_type=PrincipalType.USER,
                    principal_id=user_oid,
                    resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
                    resource_id=schedule.id,
                    perm_bits=RoleBits.OWNER,
                    session=mongo_session,
                )
        usernames = await self._lookup_usernames([schedule.run_as_user_id])
        return ScheduleAccess(
            schedule=schedule,
            permissions=ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True),
            run_as_username=usernames.get(schedule.run_as_user_id) if schedule.run_as_user_id else None,
        )

    async def list_schedules(self, workflow_id: str, user_id: str) -> list[ScheduleAccess]:
        workflow_oid = _object_id(workflow_id, "Workflow")
        user_oid = _object_id(user_id, "User")
        await self._require_workflow_permission(workflow_oid, user_oid, "VIEW")
        accessible_ids = await self._acl_service.get_accessible_resource_ids(
            user_id=user_oid,
            resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
        )
        schedule_ids = [_object_id(resource_id, "Schedule") for resource_id in accessible_ids]
        if not schedule_ids:
            return []
        schedules = (
            await WorkflowSchedule.find(
                {
                    "_id": {"$in": schedule_ids},
                    "workflow_definition_id": workflow_oid,
                }
            )
            .sort("-created_at")
            .to_list()
        )
        permissions_by_id = await self._acl_service.get_user_permissions_for_resources(
            user_id=user_oid,
            resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
            resource_ids=[schedule.id for schedule in schedules],
        )
        visible_schedules = [schedule for schedule in schedules if permissions_by_id[schedule.id].VIEW]
        usernames = await self._lookup_usernames(schedule.run_as_user_id for schedule in visible_schedules)
        return [
            ScheduleAccess(
                schedule=schedule,
                permissions=permissions_by_id[schedule.id],
                run_as_username=usernames.get(schedule.run_as_user_id) if schedule.run_as_user_id else None,
            )
            for schedule in visible_schedules
        ]

    async def get_schedule(self, workflow_id: str, schedule_id: str, user_id: str) -> ScheduleAccess:
        access = await self._load_authorized_schedule(
            workflow_id,
            schedule_id,
            user_id,
            workflow_permission="VIEW",
            schedule_permission="VIEW",
        )
        return await self._with_run_as_username(access)

    async def update_schedule(
        self,
        workflow_id: str,
        schedule_id: str,
        data: ScheduleUpdateRequest,
        user_id: str,
    ) -> ScheduleAccess:
        user_oid = _object_id(user_id, "User")
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                access = await self._load_authorized_schedule(
                    workflow_id,
                    schedule_id,
                    user_id,
                    workflow_permission="EDIT",
                    schedule_permission="EDIT",
                    session=mongo_session,
                )
                updates = await self._validated_updates(
                    access.schedule,
                    data,
                    user_id,
                    user_oid,
                    mongo_session,
                )
                schedule = await self._schedule_repository.update_schedule(
                    access.schedule.id,
                    access.schedule.workflow_definition_id,
                    updates,
                    mongo_session,
                )
        if schedule is None:
            raise _http_error(status.HTTP_404_NOT_FOUND, ErrorCode.RESOURCE_NOT_FOUND, "Schedule not found")
        return await self._with_run_as_username(
            ScheduleAccess(
                schedule=schedule,
                permissions=access.permissions,
            )
        )

    async def toggle_schedule(
        self,
        workflow_id: str,
        schedule_id: str,
        enabled: bool,
        user_id: str,
    ) -> ScheduleAccess:
        user_oid = _object_id(user_id, "User")
        unchanged_access: ScheduleAccess | None = None
        schedule: WorkflowSchedule | None = None
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                access = await self._load_authorized_schedule(
                    workflow_id,
                    schedule_id,
                    user_id,
                    workflow_permission="EDIT",
                    schedule_permission="EDIT",
                    session=mongo_session,
                )
                # Checked before the idempotency short-circuit: enabling an unpinned schedule is
                # always a 409, even when it is already enabled (a legacy row the worker will disable).
                if enabled and access.schedule.workflow_version is None:
                    raise _http_error(
                        status.HTTP_409_CONFLICT,
                        ErrorCode.CONFLICT,
                        "Select a workflow version before enabling this schedule",
                    )
                # Idempotent: no DB update when the state already matches
                if access.schedule.enabled == enabled:
                    unchanged_access = access
                else:
                    updates = await self._toggle_updates(
                        access.schedule,
                        enabled,
                        user_id,
                        user_oid,
                        mongo_session,
                    )
                    schedule = await self._schedule_repository.update_schedule(
                        access.schedule.id,
                        access.schedule.workflow_definition_id,
                        updates,
                        mongo_session,
                    )
        if unchanged_access is not None:
            return await self._with_run_as_username(unchanged_access)
        if schedule is None:
            raise _http_error(status.HTTP_404_NOT_FOUND, ErrorCode.RESOURCE_NOT_FOUND, "Schedule not found")
        return await self._with_run_as_username(
            ScheduleAccess(
                schedule=schedule,
                permissions=access.permissions,
            )
        )

    async def delete_schedule(self, workflow_id: str, schedule_id: str, user_id: str) -> None:
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                access = await self._load_authorized_schedule(
                    workflow_id,
                    schedule_id,
                    user_id,
                    workflow_permission="EDIT",
                    schedule_permission="DELETE",
                    session=mongo_session,
                )
                await access.schedule.delete(session=mongo_session)
                deleted_acl_count = await self._acl_service.delete_acl_entries_for_resource(
                    resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
                    resource_id=access.schedule.id,
                    session=mongo_session,
                )
                if deleted_acl_count == 0:
                    raise RuntimeError("Schedule ACL cleanup failed")

    async def _load_schedule(
        self,
        workflow_id: PydanticObjectId,
        schedule_id: PydanticObjectId,
        session: AsyncClientSession | None = None,
    ) -> WorkflowSchedule:
        schedule = await WorkflowSchedule.find_one(
            WorkflowSchedule.id == schedule_id,
            WorkflowSchedule.workflow_definition_id == workflow_id,
            session=session,
        )
        if schedule is None:
            raise _http_error(status.HTTP_404_NOT_FOUND, ErrorCode.RESOURCE_NOT_FOUND, "Schedule not found")
        return schedule

    async def _load_authorized_schedule(
        self,
        workflow_id: str,
        schedule_id: str,
        user_id: str,
        workflow_permission: str,
        schedule_permission: str,
        session: AsyncClientSession | None = None,
    ) -> ScheduleAccess:
        workflow_oid = _object_id(workflow_id, "Workflow")
        schedule_oid = _object_id(schedule_id, "Schedule")
        user_oid = _object_id(user_id, "User")
        await self._require_workflow_permission(
            workflow_oid,
            user_oid,
            workflow_permission,
            session=session,
        )
        schedule = await self._load_schedule(workflow_oid, schedule_oid, session=session)
        permissions = await self._acl_service.check_user_permission(
            user_id=user_oid,
            resource_type=RegistryResourceType.WORKFLOW_SCHEDULE.value,
            resource_id=schedule.id,
            required_permission=schedule_permission,
            session=session,
        )
        return ScheduleAccess(schedule=schedule, permissions=permissions)

    async def _require_workflow_permission(
        self,
        workflow_id: PydanticObjectId,
        user_id: PydanticObjectId,
        permission: str,
        session: AsyncClientSession | None = None,
    ) -> WorkflowDefinition:
        workflow = await WorkflowDefinition.get(workflow_id, session=session)
        if workflow is None:
            raise _http_error(status.HTTP_404_NOT_FOUND, ErrorCode.RESOURCE_NOT_FOUND, "Workflow not found")
        await self._acl_service.check_user_permission(
            user_id=user_id,
            resource_type=RegistryResourceType.WORKFLOW.value,
            resource_id=workflow_id,
            required_permission=permission,
            session=session,
        )
        return workflow

    async def _resolve_and_authorize_version(
        self,
        workflow: WorkflowDefinition,
        version: int,
        user_id: str,
        *,
        session: AsyncClientSession | None = None,
    ) -> PreparedWorkflowRunDefinition:
        try:
            prepared = await resolve_workflow_version(workflow, version, session=session)
        except WorkflowVersionNotFoundError as exc:
            raise _http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INVALID_PARAMETER,
                str(exc),
            ) from exc

        try:
            await check_run_principal_access(user_id, prepared.definition, session=session)
        except RunAccessDeniedError as exc:
            raise _http_error(
                status.HTTP_403_FORBIDDEN,
                ErrorCode.INSUFFICIENT_PERMISSIONS,
                str(exc),
            ) from exc
        except RuntimeError as exc:
            raise _http_error(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                ErrorCode.SERVICE_UNAVAILABLE,
                str(exc),
            ) from exc

        return prepared

    async def _lookup_usernames(
        self,
        user_ids: Iterable[PydanticObjectId | None],
    ) -> dict[PydanticObjectId, str | None]:
        unique_ids = list(dict.fromkeys(uid for uid in user_ids if uid is not None))
        if not unique_ids:
            return {}
        users = await User.find({"_id": {"$in": unique_ids}}).to_list()
        result: dict[PydanticObjectId, str | None] = {}
        for user in users:
            if user.id is None:
                continue
            # Never fall back to email: every schedule viewer sees this name.
            display_name = (user.username or user.name or "").strip() or None
            result[user.id] = display_name
        return result

    async def _with_run_as_username(self, access: ScheduleAccess) -> ScheduleAccess:
        run_as_id = access.schedule.run_as_user_id
        if run_as_id is None:
            return access
        usernames = await self._lookup_usernames([run_as_id])
        return ScheduleAccess(
            schedule=access.schedule,
            permissions=access.permissions,
            run_as_username=usernames.get(run_as_id),
        )

    async def _validated_updates(
        self,
        schedule: WorkflowSchedule,
        data: ScheduleUpdateRequest,
        user_id: str,
        user_oid: PydanticObjectId,
        session: AsyncClientSession,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = data.model_dump(exclude_unset=True)
        if "workflow_version" in updates and updates["workflow_version"] is None:
            raise _http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INVALID_PARAMETER,
                "workflow_version cannot be null",
            )
        cron_expression = updates.get("cron_expression", schedule.cron_expression)
        timezone_name = updates.get("timezone", schedule.timezone)
        if cron_expression is None:
            raise _http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INVALID_PARAMETER,
                "cron_expression cannot be null",
            )
        if timezone_name is None:
            raise _http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INVALID_PARAMETER,
                "timezone cannot be null",
            )
        self._validate(cron_expression, timezone_name)

        version_changed = "workflow_version" in updates and updates["workflow_version"] != schedule.workflow_version
        input_changed = "initial_input" in updates and updates["initial_input"] != schedule.initial_input
        if version_changed or input_changed:
            target_version = updates.get("workflow_version", schedule.workflow_version)
            if target_version is None:
                raise _http_error(
                    status.HTTP_409_CONFLICT,
                    ErrorCode.CONFLICT,
                    "Select a workflow version before changing this schedule's input",
                )
            workflow = await WorkflowDefinition.get(schedule.workflow_definition_id, session=session)
            if workflow is None:
                raise _http_error(status.HTTP_404_NOT_FOUND, ErrorCode.RESOURCE_NOT_FOUND, "Workflow not found")
            await self._resolve_and_authorize_version(workflow, target_version, user_id, session=session)
            updates["run_as_user_id"] = user_oid
            disabled_reason = getattr(schedule, "disabled_reason", None)
            if disabled_reason is not None and disabled_reason != ScheduleDisabledReason.WORKFLOW_UNAVAILABLE:
                updates["disabled_reason"] = None

        cron_changed = cron_expression != schedule.cron_expression or timezone_name != schedule.timezone
        if schedule.enabled and cron_changed:
            updates["next_run_at"] = calculate_next_run_at(cron_expression, timezone_name)
        updates["updated_at"] = datetime.now(UTC)
        return updates

    async def _toggle_updates(
        self,
        schedule: WorkflowSchedule,
        enabled: bool,
        user_id: str,
        user_oid: PydanticObjectId,
        session: AsyncClientSession,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {
            "enabled": enabled,
            "disabled_reason": None,
            "locked_until": None,
            "lease_token": None,
            "updated_at": datetime.now(UTC),
        }
        if enabled:
            workflow = await WorkflowDefinition.get(schedule.workflow_definition_id, session=session)
            if workflow is None or not workflow.enabled:
                raise _http_error(
                    status.HTTP_409_CONFLICT,
                    ErrorCode.CONFLICT,
                    "Workflow must be enabled before scheduling",
                )
            # toggle_schedule already returned 409 for an unpinned schedule before calling this.
            await self._resolve_and_authorize_version(workflow, schedule.workflow_version, user_id, session=session)
            updates["run_as_user_id"] = user_oid
            updates["next_run_at"] = calculate_next_run_at(schedule.cron_expression, schedule.timezone)
        else:
            updates["next_run_at"] = None
        return updates

    @staticmethod
    def _validate(cron_expression: str, timezone_name: str) -> None:
        try:
            validate_schedule(cron_expression, timezone_name)
        except ValueError as exc:
            raise _http_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INVALID_PARAMETER,
                str(exc),
            ) from exc

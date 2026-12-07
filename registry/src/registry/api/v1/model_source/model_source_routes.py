import logging
import math

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import status as http_status

from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.models.embedding_reindex_job import EmbeddingReindexJob
from registry_pkgs.models.enums import ModelSourceMode, ModelSourceProviderType
from registry_pkgs.models.model_source import (
    AnthropicModelConfig,
    AwsBedrockModelConfig,
    AzureOpenAIModelConfig,
    ModelSource,
    OpenAIModelConfig,
)

from ....auth.dependencies import CurrentUser
from ....core.telemetry_decorators import track_registry_operation
from ....deps import (
    get_embedding_reindex_job_service,
    get_model_gateway_selection_service,
    get_model_source_crud_service,
)
from ....schemas.errors import ErrorCode, concurrent_modification_error, create_error_detail
from ....schemas.model_source_api_schemas import (
    AnthropicModelConfigResponse,
    AwsBedrockModelConfigResponse,
    AzureOpenAIModelConfigResponse,
    EmbeddingReindexJobListResponse,
    EmbeddingReindexJobResponse,
    ModelGatewaySelectionResponse,
    ModelSourceCreateRequest,
    ModelSourceDeleteResponse,
    ModelSourceDetailResponse,
    ModelSourceListItemResponse,
    ModelSourcePagedResponse,
    ModelSourceProviderConfigResponse,
    ModelSourceUpdateRequest,
    OpenAIModelConfigResponse,
    SetDefaultWorkflowModelRequest,
    SetEmbeddingModelRequest,
    SetSkillScanModelRequest,
)
from ....schemas.server_api_schemas import PaginationMetadata
from ....services.embedding_reindex_job_service import (
    EmbeddingModelSmokeTestError,
    EmbeddingReindexAlreadyRunningError,
    EmbeddingReindexFederationSyncActiveError,
    EmbeddingReindexJobService,
)
from ....services.model_gateway_selection_service import (
    ModelGatewaySelectionService,
    ModelSourceModeMismatchError,
    ModelSourceNotFoundError,
)
from ....services.model_metadata_service import get_model_metadata
from ....services.model_source_crud_service import ModelSourceCrudService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Model Source Management"])


def _to_response_config(
    config: AwsBedrockModelConfig | AzureOpenAIModelConfig | AnthropicModelConfig | OpenAIModelConfig,
) -> ModelSourceProviderConfigResponse:
    if isinstance(config, AwsBedrockModelConfig):
        return AwsBedrockModelConfigResponse(
            awsRegion=config.awsRegion,
            modelIdOrArn=config.modelIdOrArn,
            baseModelId=config.baseModelId,
        )
    if isinstance(config, AzureOpenAIModelConfig):
        return AzureOpenAIModelConfigResponse(
            endpoint=config.endpoint,
            deploymentName=config.deploymentName,
            baseModelId=config.baseModelId,
            apiVersion=config.apiVersion,
            hasApiKey=bool(config.apiKeyEncrypted),
        )
    response_cls = (
        AnthropicModelConfigResponse if isinstance(config, AnthropicModelConfig) else OpenAIModelConfigResponse
    )
    return response_cls(
        modelId=config.modelId,
        baseUrl=config.baseUrl,
        hasApiKey=bool(config.apiKeyEncrypted),
    )


def _to_list_item(source: ModelSource) -> ModelSourceListItemResponse:
    return ModelSourceListItemResponse(
        id=str(source.id),
        displayName=source.displayName,
        description=source.description,
        tags=source.tags,
        mode=source.mode,
        providerType=source.providerConfig.providerType,
        createdAt=source.createdAt,
        updatedAt=source.updatedAt,
    )


def _to_detail(source: ModelSource, *, include_metadata: bool) -> ModelSourceDetailResponse:
    base = _to_list_item(source)
    return ModelSourceDetailResponse(
        **base.model_dump(),
        providerConfig=_to_response_config(source.providerConfig),
        metadata=get_model_metadata(source.providerConfig) if include_metadata else None,
        createdBy=source.createdBy,
        updatedBy=source.updatedBy,
    )


def _to_reindex_job_response(job: EmbeddingReindexJob) -> EmbeddingReindexJobResponse:
    return EmbeddingReindexJobResponse(
        id=str(job.id),
        status=job.status,
        targetEmbeddingModelSourceId=str(job.targetEmbeddingModelSourceId),
        previousEmbeddingModelSourceId=(
            str(job.previousEmbeddingModelSourceId) if job.previousEmbeddingModelSourceId else None
        ),
        previousCollectionGeneration=job.previousCollectionGeneration,
        requestedBy=job.requestedBy,
        startedAt=job.startedAt,
        switchedAt=job.switchedAt,
        finishedAt=job.finishedAt,
        attempts=job.attempts,
        error=job.error,
        lastError=job.lastError,
        leaseOwner=job.leaseOwner,
        leaseExpiresAt=job.leaseExpiresAt,
        heartbeatAt=job.heartbeatAt,
    )


async def _required_source(model_source_id: str, service: ModelSourceCrudService) -> ModelSource:
    source = await service.get_source(model_source_id)
    if source is None:
        raise HTTPException(
            http_status.HTTP_404_NOT_FOUND,
            detail=create_error_detail(ErrorCode.NOT_FOUND, "Model source not found"),
        )
    return source


@router.post("/model-sources", response_model=ModelSourceDetailResponse, status_code=http_status.HTTP_201_CREATED)
@track_registry_operation("create", resource_type="model_source")
async def create_model_source(
    data: ModelSourceCreateRequest,
    user_context: CurrentUser,
    service: ModelSourceCrudService = Depends(get_model_source_crud_service),
):
    try:
        source = await service.create_source(
            display_name=data.displayName,
            description=data.description,
            tags=data.tags,
            mode=data.mode,
            provider_config=data.providerConfig,
            created_by=str(user_context["user_id"]),
        )
        return _to_detail(source, include_metadata=False)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to create model source")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.get("/model-sources", response_model=ModelSourcePagedResponse)
@track_registry_operation("list", resource_type="model_source")
async def list_model_sources(
    user_context: CurrentUser,
    mode: ModelSourceMode | None = Query(default=None),
    providerType: ModelSourceProviderType | None = Query(default=None),
    tag: str | None = Query(default=None),
    query: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    service: ModelSourceCrudService = Depends(get_model_source_crud_service),
):
    try:
        items, total = await service.list_sources(
            mode=mode,
            provider_type=providerType,
            tag=tag,
            keyword=query,
            page=page,
            page_size=per_page,
        )
        return ModelSourcePagedResponse(
            modelSources=[_to_list_item(source) for source in items],
            pagination=PaginationMetadata(
                total=total,
                page=page,
                perPage=per_page,
                totalPages=math.ceil(total / per_page) if total else 0,
            ),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to list model sources")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.get("/model-sources/{model_source_id}", response_model=ModelSourceDetailResponse)
@track_registry_operation("read", resource_type="model_source")
async def get_model_source(
    model_source_id: str,
    user_context: CurrentUser,
    service: ModelSourceCrudService = Depends(get_model_source_crud_service),
):
    try:
        source = await _required_source(model_source_id, service)
        return _to_detail(source, include_metadata=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to get model source %s", model_source_id)
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.patch("/model-sources/{model_source_id}", response_model=ModelSourceDetailResponse)
@track_registry_operation("update", resource_type="model_source")
async def update_model_source(
    model_source_id: str,
    data: ModelSourceUpdateRequest,
    user_context: CurrentUser,
    service: ModelSourceCrudService = Depends(get_model_source_crud_service),
):
    try:
        source = await _required_source(model_source_id, service)
        changes = {field: getattr(data, field) for field in data.model_fields_set}
        source = await service.update_source(source, changes, updated_by=str(user_context["user_id"]))
        return _to_detail(source, include_metadata=False)
    except HTTPException:
        raise
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT,
            detail=create_error_detail(ErrorCode.CONFLICT, str(exc)),
        ) from exc
    except Exception as exc:
        logger.exception("Failed to update model source %s", model_source_id)
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.delete("/model-sources/{model_source_id}", response_model=ModelSourceDeleteResponse)
@track_registry_operation("delete", resource_type="model_source")
async def delete_model_source(
    model_source_id: str,
    user_context: CurrentUser,
    service: ModelSourceCrudService = Depends(get_model_source_crud_service),
):
    try:
        source = await _required_source(model_source_id, service)
        if await service.is_in_use(model_source_id):
            raise HTTPException(
                http_status.HTTP_409_CONFLICT,
                detail=create_error_detail(
                    ErrorCode.CONFLICT,
                    "Model source is in use and cannot be deleted",
                ),
            )
        source = await service.soft_delete(source)
        return ModelSourceDeleteResponse(id=str(source.id), deletedAt=source.deletedAt)
    except HTTPException:
        raise
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except Exception as exc:
        logger.exception("Failed to delete model source %s", model_source_id)
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.get("/model-gateway/selection", response_model=ModelGatewaySelectionResponse)
@track_registry_operation("read", resource_type="model_gateway_selection")
async def get_model_gateway_selection(
    user_context: CurrentUser,
    selection_service: ModelGatewaySelectionService = Depends(get_model_gateway_selection_service),
):
    try:
        selection = await selection_service.get_selection()
        return ModelGatewaySelectionResponse(
            defaultWorkflowModelSourceId=(
                str(selection.defaultWorkflowModelSourceId) if selection.defaultWorkflowModelSourceId else None
            ),
            embeddingModelSourceId=(
                str(selection.embeddingModelSourceId) if selection.embeddingModelSourceId else None
            ),
            skillScanModelSourceId=(
                str(selection.skillScanModelSourceId) if selection.skillScanModelSourceId else None
            ),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to get model gateway selection")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.put(
    "/model-gateway/selection/default-workflow-model",
    response_model=ModelGatewaySelectionResponse,
)
@track_registry_operation("set_default_workflow_model", resource_type="model_gateway_selection")
async def set_default_workflow_model(
    data: SetDefaultWorkflowModelRequest,
    user_context: CurrentUser,
    selection_service: ModelGatewaySelectionService = Depends(get_model_gateway_selection_service),
):
    try:
        selection = await selection_service.set_default_workflow_model(
            data.modelSourceId,
            updated_by=str(user_context["user_id"]),
        )
        return ModelGatewaySelectionResponse(
            defaultWorkflowModelSourceId=str(selection.defaultWorkflowModelSourceId),
            embeddingModelSourceId=(
                str(selection.embeddingModelSourceId) if selection.embeddingModelSourceId else None
            ),
            skillScanModelSourceId=(
                str(selection.skillScanModelSourceId) if selection.skillScanModelSourceId else None
            ),
        )
    except ModelSourceNotFoundError as exc:
        raise HTTPException(
            http_status.HTTP_404_NOT_FOUND, detail=create_error_detail(ErrorCode.NOT_FOUND, str(exc))
        ) from exc
    except ModelSourceModeMismatchError as exc:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT, detail=create_error_detail(ErrorCode.CONFLICT, str(exc))
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to set default workflow model")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.put(
    "/model-gateway/selection/skill-scan-model",
    response_model=ModelGatewaySelectionResponse,
    description="Set the ModelSource (mode CHAT) used for skill security scanning. A null modelSourceId "
    "clears the slot, so scanning falls back to the default workflow model. Returns 404 if the source is "
    "unknown or soft-deleted, 409 if it is not a CHAT source or its provider is not AWS Bedrock or Azure OpenAI.",
)
@track_registry_operation("set_skill_scan_model", resource_type="model_gateway_selection")
async def set_skill_scan_model(
    data: SetSkillScanModelRequest,
    user_context: CurrentUser,
    selection_service: ModelGatewaySelectionService = Depends(get_model_gateway_selection_service),
):
    try:
        selection = await selection_service.set_skill_scan_model(
            data.modelSourceId,
            updated_by=str(user_context["user_id"]),
        )
        return ModelGatewaySelectionResponse(
            defaultWorkflowModelSourceId=(
                str(selection.defaultWorkflowModelSourceId) if selection.defaultWorkflowModelSourceId else None
            ),
            embeddingModelSourceId=(
                str(selection.embeddingModelSourceId) if selection.embeddingModelSourceId else None
            ),
            skillScanModelSourceId=(
                str(selection.skillScanModelSourceId) if selection.skillScanModelSourceId else None
            ),
        )
    except ModelSourceNotFoundError as exc:
        raise HTTPException(
            http_status.HTTP_404_NOT_FOUND, detail=create_error_detail(ErrorCode.NOT_FOUND, str(exc))
        ) from exc
    except ModelSourceModeMismatchError as exc:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT, detail=create_error_detail(ErrorCode.CONFLICT, str(exc))
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to set skill scan model")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.put(
    "/model-gateway/selection/embedding-model",
    response_model=ModelGatewaySelectionResponse,
    status_code=http_status.HTTP_202_ACCEPTED,
    description="Starts switching the ModelSource used for vector embedding. The target model is smoke-tested "
    "synchronously, before anything is written. 202 means a background reindex job has started to re-embed "
    "every document; the response body is the currently active selection, which changes only when that job "
    "completes. Returns 409 if a reindex is already running, a federation sync is in flight, or the source is "
    "not an embedding source. Returns 502 if the smoke test fails; no job is created and the selection is "
    "unchanged.",
)
@track_registry_operation("set_embedding_model", resource_type="model_gateway_selection")
async def set_embedding_model(
    data: SetEmbeddingModelRequest,
    user_context: CurrentUser,
    reindex_job_service: EmbeddingReindexJobService = Depends(get_embedding_reindex_job_service),
):
    try:
        selection = await reindex_job_service.trigger_reindex(
            data.modelSourceId,
            updated_by=str(user_context["user_id"]),
        )
        return ModelGatewaySelectionResponse(
            defaultWorkflowModelSourceId=(
                str(selection.defaultWorkflowModelSourceId) if selection.defaultWorkflowModelSourceId else None
            ),
            # Null-safe: the 202 body echoes the CURRENT selection, which is None on a legacy
            # deployment that has never committed an embedding generation.
            embeddingModelSourceId=(
                str(selection.embeddingModelSourceId) if selection.embeddingModelSourceId else None
            ),
            skillScanModelSourceId=(
                str(selection.skillScanModelSourceId) if selection.skillScanModelSourceId else None
            ),
        )
    except ModelSourceNotFoundError as exc:
        raise HTTPException(
            http_status.HTTP_404_NOT_FOUND, detail=create_error_detail(ErrorCode.NOT_FOUND, str(exc))
        ) from exc
    except ModelSourceModeMismatchError as exc:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT, detail=create_error_detail(ErrorCode.CONFLICT, str(exc))
        ) from exc
    except (EmbeddingReindexAlreadyRunningError, EmbeddingReindexFederationSyncActiveError) as exc:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT, detail=create_error_detail(ErrorCode.CONFLICT, str(exc))
        ) from exc
    except EmbeddingModelSmokeTestError as exc:
        raise HTTPException(
            http_status.HTTP_502_BAD_GATEWAY,
            detail=create_error_detail(ErrorCode.EXTERNAL_SERVICE_ERROR, str(exc)),
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to set embedding model")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc


@router.get(
    "/model-gateway/selection/embedding-model/reindex-jobs",
    response_model=EmbeddingReindexJobListResponse,
    description="Lists recent embedding-model reindex jobs, newest first. `status` `running` covers both the "
    "corpus sweep and the grace period; a set `switchedAt` means the new generation is already committed. "
    "`error` is the terminal failure reason; `lastError` is the most recent failed attempt. `attempts` counts "
    "lease claims, not operator retries, so a job that ran cleanly on its first try shows `attempts == 1`.",
)
@track_registry_operation("list", resource_type="embedding_reindex_job")
async def list_embedding_reindex_jobs(
    user_context: CurrentUser,
    limit: int = Query(default=10, ge=1, le=50),
    reindex_job_service: EmbeddingReindexJobService = Depends(get_embedding_reindex_job_service),
):
    try:
        jobs = await reindex_job_service.list_jobs(limit=limit)
        return EmbeddingReindexJobListResponse(jobs=[_to_reindex_job_response(job) for job in jobs])
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to list embedding reindex jobs")
        raise HTTPException(
            http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=create_error_detail(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        ) from exc

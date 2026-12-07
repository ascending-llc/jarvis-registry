from datetime import UTC, datetime
from typing import Any

from beanie import PydanticObjectId
from bson.errors import InvalidId
from fastapi import HTTPException
from fastapi import status as http_status
from pydantic import BaseModel

from registry.utils.crypto_utils import encrypt_value
from registry_pkgs.core.crypto_utils import is_encrypted
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.embedding_reindex_job_repository import get_active_embedding_reindex_job
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.models.enums import ModelSourceMode, ModelSourceProviderType
from registry_pkgs.models.model_source import (
    AnthropicModelConfig,
    AwsBedrockModelConfig,
    AzureOpenAIModelConfig,
    FirstPartyModelConfig,
    ModelSource,
    OpenAIModelConfig,
)
from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode
from registry_pkgs.skill_scan.plan import SKILL_SCAN_PROVIDER_TYPES
from registry_pkgs.workflows.compiler import flatten_workflow_nodes

from ..schemas.errors import ErrorCode, create_error_detail
from ..schemas.model_source_api_schemas import (
    AnthropicModelConfigInput,
    AwsBedrockModelConfigInput,
    AzureOpenAIModelConfigInput,
    ModelSourceProviderConfigInput,
    OpenAIModelConfigInput,
)
from .model_gateway_selection_service import ModelGatewaySelectionService, ModelSourceModeMismatchError

StoredProviderConfig = AwsBedrockModelConfig | AzureOpenAIModelConfig | AnthropicModelConfig | OpenAIModelConfig

# Fields whose change moves an embedding to a different vector space (different model / different
# Azure resource+deployment / different OpenAI-compatible vendor). Editing them on the source backing the
# ACTIVE embedding selection would leave every existing vector unreadable, so they are rejected there (a
# new generation must reindex). apiKey rotation, apiVersion, and a Bedrock awsRegion change (same model)
# do NOT change the space. Anthropic is absent: it has no embedding API, so it is never in embedding mode.
_VECTOR_SPACE_FIELDS: dict[type, tuple[str, ...]] = {
    AwsBedrockModelConfig: ("modelIdOrArn",),
    AzureOpenAIModelConfig: ("deploymentName", "endpoint"),
    OpenAIModelConfig: ("modelId", "baseUrl"),
}
_SKILL_SCAN_PROVIDER_ERROR = (
    "Cannot switch the selected skill-scan model source to this provider: skill content must not leave the "
    "client's cloud account, so only AWS Bedrock and Azure OpenAI can scan skills. Select a different "
    "skill-scan model first."
)
_ACTIVE_SOURCE_VECTOR_SPACE_ERROR = (
    "Cannot change the embedding model or endpoint of the model source backing the active embedding "
    "selection; this would make existing vectors unreadable. Create a new ModelSource and call "
    "PUT /model-gateway/selection/embedding-model to run a reindex instead."
)


def _assert_vector_space_unchanged(old: StoredProviderConfig, new: StoredProviderConfig) -> None:
    """Raise ValueError (→ 409) if ``new`` would change ``old``'s vector space. A provider-type switch
    is the most drastic such change, so a type mismatch is rejected outright."""
    if type(old) is not type(new):
        raise ValueError(_ACTIVE_SOURCE_VECTOR_SPACE_ERROR)
    for field in _VECTOR_SPACE_FIELDS.get(type(new), ()):
        if getattr(old, field) != getattr(new, field):
            raise ValueError(_ACTIVE_SOURCE_VECTOR_SPACE_ERROR)


class _WorkflowNodesProjection(BaseModel):
    """Projection that loads only a definition's node tree for the delete-guard scan."""

    nodes: list[WorkflowNode]


class ModelSourceCrudService:
    def __init__(self, *, model_gateway_selection_service: ModelGatewaySelectionService) -> None:
        self._selection_service = model_gateway_selection_service

    @staticmethod
    def _encrypt_secret(secret: str) -> str:
        return secret if is_encrypted(secret) else encrypt_value(secret)

    @classmethod
    def _to_stored_config(cls, config: ModelSourceProviderConfigInput) -> StoredProviderConfig:
        if isinstance(config, AwsBedrockModelConfigInput):
            return AwsBedrockModelConfig(
                awsRegion=config.awsRegion,
                modelIdOrArn=config.modelIdOrArn,
                baseModelId=config.baseModelId,
            )
        if isinstance(config, AzureOpenAIModelConfigInput):
            return AzureOpenAIModelConfig(
                endpoint=config.endpoint,
                deploymentName=config.deploymentName,
                baseModelId=config.baseModelId,
                apiVersion=config.apiVersion,
                apiKeyEncrypted=cls._encrypt_secret(config.apiKey) if config.apiKey else None,
            )
        if isinstance(config, (AnthropicModelConfigInput, OpenAIModelConfigInput)):
            stored_cls = AnthropicModelConfig if isinstance(config, AnthropicModelConfigInput) else OpenAIModelConfig
            return stored_cls(
                modelId=config.modelId,
                baseUrl=config.baseUrl,
                apiKeyEncrypted=cls._encrypt_secret(config.apiKey) if config.apiKey else None,
            )
        raise ValueError(f"Unsupported provider config: {type(config).__name__}")

    @staticmethod
    def _validate_config_for_mode(config: StoredProviderConfig, mode: ModelSourceMode) -> None:
        """Reject (provider, mode) combinations that cannot work. Anthropic has no embedding API."""
        if isinstance(config, AnthropicModelConfig) and mode == ModelSourceMode.EMBEDDING:
            raise HTTPException(
                http_status.HTTP_400_BAD_REQUEST,
                detail=create_error_detail(
                    ErrorCode.INVALID_REQUEST,
                    "Anthropic does not provide embedding models; use mode 'chat' or a different provider.",
                ),
            )

    @staticmethod
    def _require_first_party_key(config: StoredProviderConfig) -> None:
        """First-party providers have no ambient identity, so an API key must always be present."""
        if isinstance(config, FirstPartyModelConfig) and not config.apiKeyEncrypted:
            raise HTTPException(
                http_status.HTTP_400_BAD_REQUEST,
                detail=create_error_detail(
                    ErrorCode.INVALID_REQUEST,
                    "An API key is required for first-party (Anthropic / OpenAI) model sources. "
                    "Re-enter it when changing the provider type or baseUrl.",
                ),
            )

    async def create_source(
        self,
        *,
        display_name: str,
        description: str | None,
        tags: list[str],
        mode: ModelSourceMode,
        provider_config: ModelSourceProviderConfigInput,
        created_by: str | None,
    ) -> ModelSource:
        stored_config = self._to_stored_config(provider_config)
        self._validate_config_for_mode(stored_config, mode)
        self._require_first_party_key(stored_config)
        source = ModelSource(
            displayName=display_name,
            description=description,
            tags=tags,
            mode=mode,
            providerConfig=stored_config,
            createdBy=created_by,
            updatedBy=created_by,
        )
        await source.insert()
        return source

    async def get_source(self, model_source_id: str) -> ModelSource | None:
        try:
            object_id = PydanticObjectId(model_source_id)
        except (InvalidId, TypeError, ValueError):
            return None
        source = await ModelSource.get(object_id)
        if source is None or source.deletedAt is not None:
            return None
        return source

    async def list_sources(
        self,
        *,
        mode: ModelSourceMode | None = None,
        provider_type: ModelSourceProviderType | None = None,
        tag: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ModelSource], int]:
        filters: list[dict[str, Any]] = [{"$or": [{"deletedAt": None}, {"deletedAt": {"$exists": False}}]}]
        if mode:
            filters.append({"mode": mode.value})
        if provider_type:
            filters.append({"providerConfig.providerType": provider_type.value})
        if tag:
            filters.append({"tags": tag})
        if keyword:
            filters.append({"$text": {"$search": keyword}})
        query: dict[str, Any] = filters[0] if len(filters) == 1 else {"$and": filters}
        finder = ModelSource.find(query)
        total = await finder.count()
        items = await finder.sort("-updatedAt").skip((page - 1) * page_size).limit(page_size).to_list()
        return items, total

    async def update_source(
        self,
        source: ModelSource,
        changes: dict[str, Any],
        *,
        updated_by: str | None,
    ) -> ModelSource:
        snapshot = source.updatedAt
        if "displayName" in changes:
            source.displayName = changes["displayName"]
        if "description" in changes:
            source.description = changes["description"]
        if "tags" in changes:
            source.tags = changes["tags"]
        if "mode" in changes:
            # Guard the gateway-selection invariant: a source referenced as a default slot
            # must keep the mode that slot requires. Symmetric with the delete guard.
            if changes["mode"] != source.mode and await self.is_in_use(str(source.id)):
                raise ModelSourceModeMismatchError(
                    "Cannot change the mode of a model source that is in use "
                    "(referenced by a gateway default selection or a workflow node)"
                )
            source.mode = changes["mode"]
        provider_config = changes.get("providerConfig")
        if provider_config is not None:
            # The reindex executor reloads this source at sweep time, so changing its provider config
            # mid-reindex would embed the whole corpus with credentials/model settings that were never
            # smoke-tested. Refuse the change while this source is the active reindex target.
            active_job = await get_active_embedding_reindex_job()
            if active_job is not None and source.id == active_job.targetEmbeddingModelSourceId:
                raise ValueError(
                    "Cannot change the provider configuration of a model source while it is being reindexed"
                )
            new_config = self._to_stored_config(provider_config)
            await self._reject_vector_space_change_on_active_source(source, new_config)
            await self._reject_disallowed_provider_on_skill_scan_source(source, new_config)
            source.providerConfig = self._preserve_existing_secret(new_config, source.providerConfig)
            self._require_first_party_key(source.providerConfig)
        # Reject an invalid (provider, mode) combo the update would leave behind — e.g. switching an
        # Anthropic source to embedding mode, or switching mode on an Anthropic source.
        self._validate_config_for_mode(source.providerConfig, source.mode)
        source.updatedBy = updated_by
        written = await guarded_set(source, expected={"deletedAt": None, "updatedAt": snapshot})
        if not written:
            raise ConcurrentModificationException("Model source was modified or deleted concurrently; reload and retry")
        return source

    async def _reject_disallowed_provider_on_skill_scan_source(
        self, source: ModelSource, new_config: StoredProviderConfig
    ) -> None:
        """Keep the selected skill-scan source on a provider allowed to scan (AS-1980 D7/D16). Without this, the
        resolver would silently drop the model and scans would quietly run without an LLM."""
        if new_config.providerType in SKILL_SCAN_PROVIDER_TYPES:
            return
        selection = await self._selection_service.get_selection_or_none()
        if selection is None or selection.skillScanModelSourceId is None:
            return
        if selection.skillScanModelSourceId != source.id:
            return
        raise ValueError(_SKILL_SCAN_PROVIDER_ERROR)

    async def _reject_vector_space_change_on_active_source(
        self, source: ModelSource, new_config: StoredProviderConfig
    ) -> None:
        """Guard the generations invariant: the source the active embedding selection points to must
        keep its vector space. Non-active sources and non-vector-space fields are unaffected."""
        selection = await self._selection_service.get_selection_or_none()
        if selection is None or selection.embeddingModelSourceId is None:
            return
        if selection.embeddingModelSourceId != source.id:
            return
        _assert_vector_space_unchanged(source.providerConfig, new_config)

    @staticmethod
    def _preserve_existing_secret(
        new_config: StoredProviderConfig,
        old_config: StoredProviderConfig,
    ) -> StoredProviderConfig:
        """Carry over the stored Azure / first-party key when an update omits a new one.

        The key is carried over only while the host it is sent to stays the same (Azure ``endpoint``,
        first-party ``baseUrl``). Otherwise an editor who never knew the key could redirect it to a host
        they chose.
        """
        if (
            isinstance(new_config, AzureOpenAIModelConfig)
            and new_config.apiKeyEncrypted is None
            and isinstance(old_config, AzureOpenAIModelConfig)
            and old_config.apiKeyEncrypted
        ):
            if new_config.endpoint != old_config.endpoint:
                # The Azure key is optional, so silently dropping it would flip the source to Workload
                # Identity (and break it for embedding, which needs a key). Make the editor re-enter it.
                raise HTTPException(
                    http_status.HTTP_400_BAD_REQUEST,
                    detail=create_error_detail(
                        ErrorCode.INVALID_REQUEST,
                        "Re-enter the API key when changing the endpoint of an Azure OpenAI model source "
                        "that has a stored key.",
                    ),
                )
            new_config.apiKeyEncrypted = old_config.apiKeyEncrypted
        if (
            isinstance(new_config, FirstPartyModelConfig)
            and new_config.apiKeyEncrypted is None
            and type(new_config) is type(old_config)
            and isinstance(old_config, FirstPartyModelConfig)
            and new_config.baseUrl == old_config.baseUrl
            and old_config.apiKeyEncrypted
        ):
            new_config.apiKeyEncrypted = old_config.apiKeyEncrypted
        return new_config

    async def is_in_use(self, model_source_id: str) -> bool:
        """Return True when a ModelSource is referenced and must not be deleted."""
        try:
            object_id = PydanticObjectId(model_source_id)
        except (InvalidId, TypeError, ValueError):
            return False
        # Read-only guard: never create the singleton as a side effect of a delete check.
        selection = await self._selection_service.get_selection_or_none()
        if selection is not None and object_id in (
            selection.defaultWorkflowModelSourceId,
            selection.embeddingModelSourceId,
            selection.skillScanModelSourceId,
        ):
            return True
        # The selection changes only at commit, so also protect a pending reindex's target from
        # deletion mid-sweep.
        active_job = await get_active_embedding_reindex_job()
        if active_job is not None and object_id == active_job.targetEmbeddingModelSourceId:
            return True
        return await self._referenced_by_workflow(object_id)

    @staticmethod
    async def _referenced_by_workflow(model_source_id: PydanticObjectId) -> bool:
        """Scan workflow node trees for a ModelSource reference.

        Workflow deletion is low-frequency and the recursive tree cannot be queried reliably as a
        single indexed Mongo path, so this intentionally scans definitions until the first match.
        Only the node tree is projected — the rest of each definition is never loaded.
        """
        async for definition in WorkflowDefinition.find({}).project(_WorkflowNodesProjection):
            for node in flatten_workflow_nodes(definition.nodes):
                if node.model_source_id is None:
                    continue
                try:
                    if PydanticObjectId(node.model_source_id) == model_source_id:
                        return True
                except (InvalidId, TypeError, ValueError):
                    continue
        return False

    @staticmethod
    async def soft_delete(source: ModelSource) -> ModelSource:
        snapshot = source.updatedAt
        source.deletedAt = datetime.now(UTC)
        written = await guarded_set(source, expected={"deletedAt": None, "updatedAt": snapshot})
        if not written:
            raise ConcurrentModificationException("Model source was modified or deleted concurrently; reload and retry")
        return source

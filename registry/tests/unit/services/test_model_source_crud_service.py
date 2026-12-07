from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.schemas.model_source_api_schemas import (
    AnthropicModelConfigInput,
    AwsBedrockModelConfigInput,
    AzureOpenAIModelConfigInput,
    OpenAIModelConfigInput,
)
from registry.services import model_source_crud_service as crud_module
from registry.services.model_source_crud_service import ModelSourceCrudService
from registry_pkgs.core.crypto_utils import is_encrypted
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.models.enums import ModelSourceMode, ModelSourceProviderType
from registry_pkgs.models.model_source import (
    AnthropicModelConfig,
    AwsBedrockModelConfig,
    AzureOpenAIModelConfig,
    OpenAIModelConfig,
)
from registry_pkgs.models.workflow import WorkflowNode

VALID_ID = "0" * 24
LOADED_UPDATED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class _FakeFinder:
    def __init__(self, items):
        self._items = items

    def sort(self, *_args, **_kwargs):
        return self

    def skip(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def project(self, *_args, **_kwargs):
        return self

    async def to_list(self):
        return self._items

    async def count(self):
        return len(self._items)

    def __aiter__(self):
        async def _iterate():
            for item in self._items:
                yield item

        return _iterate()


class _StubModelSource:
    """Stand-in for the Beanie ModelSource document (avoids needing DB init in unit tests)."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)
        self.insert = AsyncMock()


def _selection(**overrides) -> SimpleNamespace:
    """A ModelGatewaySelection stand-in: every model-source slot None unless overridden."""
    slots = {
        "defaultWorkflowModelSourceId": None,
        "embeddingModelSourceId": None,
        "skillScanModelSourceId": None,
    }
    return SimpleNamespace(**{**slots, **overrides})


@pytest.fixture
def selection_service() -> MagicMock:
    mock = MagicMock()
    mock.get_selection_or_none = AsyncMock(return_value=_selection())
    return mock


@pytest.fixture
def guarded_set_stub(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(crud_module, "guarded_set", mock)
    return mock


@pytest.fixture
def service(
    selection_service: MagicMock,
    guarded_set_stub: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> ModelSourceCrudService:
    monkeypatch.setattr(crud_module.WorkflowDefinition, "find", lambda *_a, **_kw: _FakeFinder([]))
    # is_in_use consults the active reindex job; default to none unless a test overrides.
    monkeypatch.setattr(crud_module, "get_active_embedding_reindex_job", AsyncMock(return_value=None))
    return ModelSourceCrudService(model_gateway_selection_service=selection_service)


def test_to_stored_config_bedrock_has_no_secret(service) -> None:
    stored = service._to_stored_config(
        AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="m")
    )
    assert isinstance(stored, AwsBedrockModelConfig)


def test_to_stored_config_encrypts_azure_api_key(service) -> None:
    stored = service._to_stored_config(
        AzureOpenAIModelConfigInput(
            endpoint="https://acme.openai.azure.com",
            deploymentName="d",
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
            apiKey="super-secret",
        )
    )
    assert isinstance(stored, AzureOpenAIModelConfig)
    assert stored.apiKeyEncrypted is not None
    assert stored.apiKeyEncrypted != "super-secret"
    assert is_encrypted(stored.apiKeyEncrypted)


def test_to_stored_config_azure_without_key_leaves_none(service) -> None:
    stored = service._to_stored_config(
        AzureOpenAIModelConfigInput(
            endpoint="https://acme.openai.azure.com",
            deploymentName="d",
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
        )
    )
    assert stored.apiKeyEncrypted is None


def test_to_stored_config_openai_encrypts_key(service) -> None:
    stored = service._to_stored_config(
        OpenAIModelConfigInput(modelId="gpt-4.1", baseUrl="https://proxy.example.com/v1", apiKey="sk-plain")
    )
    assert isinstance(stored, OpenAIModelConfig)
    assert stored.modelId == "gpt-4.1"
    assert stored.baseUrl == "https://proxy.example.com/v1"
    assert stored.apiKeyEncrypted and is_encrypted(stored.apiKeyEncrypted)


async def test_create_first_party_without_key_raises_400(service, monkeypatch) -> None:
    monkeypatch.setattr(crud_module, "ModelSource", _StubModelSource)
    with pytest.raises(HTTPException) as exc:
        await service.create_source(
            display_name="Claude",
            description=None,
            tags=[],
            mode=ModelSourceMode.CHAT,
            provider_config=AnthropicModelConfigInput(modelId="claude-sonnet-4-5"),
            created_by="u1",
        )
    assert exc.value.status_code == 400


async def test_create_anthropic_embedding_raises_400(service, monkeypatch) -> None:
    monkeypatch.setattr(crud_module, "ModelSource", _StubModelSource)
    with pytest.raises(HTTPException) as exc:
        await service.create_source(
            display_name="Claude",
            description=None,
            tags=[],
            mode=ModelSourceMode.EMBEDDING,
            provider_config=AnthropicModelConfigInput(modelId="claude-sonnet-4-5", apiKey="sk-ant"),
            created_by="u1",
        )
    assert exc.value.status_code == 400


async def test_create_first_party_inserts(service, monkeypatch) -> None:
    monkeypatch.setattr(crud_module, "ModelSource", _StubModelSource)
    source = await service.create_source(
        display_name="GPT-4.1",
        description=None,
        tags=[],
        mode=ModelSourceMode.CHAT,
        provider_config=OpenAIModelConfigInput(modelId="gpt-4.1", apiKey="sk-plain"),
        created_by="u1",
    )
    assert isinstance(source.providerConfig, OpenAIModelConfig)
    assert source.providerConfig.apiKeyEncrypted
    source.insert.assert_awaited_once()


def test_encrypt_secret_is_idempotent(service) -> None:
    once = service._encrypt_secret("secret")
    twice = service._encrypt_secret(once)
    assert twice == once


async def test_create_source_inserts_and_returns_source(service, monkeypatch) -> None:
    monkeypatch.setattr(crud_module, "ModelSource", _StubModelSource)
    provider_config = AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="m")

    source = await service.create_source(
        display_name="Claude Sonnet",
        description="desc",
        tags=["chat"],
        mode=ModelSourceMode.CHAT,
        provider_config=provider_config,
        created_by="user-1",
    )

    assert source.displayName == "Claude Sonnet"
    assert source.createdBy == "user-1"
    assert source.updatedBy == "user-1"
    assert isinstance(source.providerConfig, AwsBedrockModelConfig)
    source.insert.assert_awaited_once()


async def test_get_source_returns_none_for_invalid_id(service) -> None:
    assert await service.get_source("not-an-object-id") is None


async def test_get_source_returns_none_when_not_found(service, monkeypatch) -> None:
    monkeypatch.setattr(crud_module.ModelSource, "get", AsyncMock(return_value=None))
    assert await service.get_source(str(PydanticObjectId())) is None


async def test_get_source_returns_none_when_soft_deleted(service, monkeypatch) -> None:
    stub = SimpleNamespace(deletedAt=datetime.now(UTC))
    monkeypatch.setattr(crud_module.ModelSource, "get", AsyncMock(return_value=stub))
    assert await service.get_source(str(PydanticObjectId())) is None


async def test_get_source_returns_source_when_active(service, monkeypatch) -> None:
    stub = SimpleNamespace(deletedAt=None)
    monkeypatch.setattr(crud_module.ModelSource, "get", AsyncMock(return_value=stub))
    assert await service.get_source(str(PydanticObjectId())) is stub


async def test_list_sources_returns_items_and_count(service, monkeypatch) -> None:
    items = [SimpleNamespace(), SimpleNamespace()]
    monkeypatch.setattr(crud_module.ModelSource, "find", lambda *_a, **_kw: _FakeFinder(items))

    result_items, total = await service.list_sources()

    assert result_items == items
    assert total == 2


async def test_list_sources_applies_mode_provider_tag_and_keyword_filters(service, monkeypatch) -> None:
    captured = {}

    def _find(query):
        captured["query"] = query
        return _FakeFinder([])

    monkeypatch.setattr(crud_module.ModelSource, "find", _find)

    await service.list_sources(
        mode=ModelSourceMode.CHAT,
        provider_type=ModelSourceProviderType.AWS_BEDROCK,
        tag="prod",
        keyword="sonnet",
    )

    filters = captured["query"]["$and"]
    assert {"mode": "chat"} in filters
    assert {"providerConfig.providerType": "aws_bedrock"} in filters
    assert {"tags": "prod"} in filters
    assert {"$text": {"$search": "sonnet"}} in filters


async def test_update_source_applies_only_supplied_fields(service, guarded_set_stub) -> None:
    source = SimpleNamespace(
        displayName="old",
        description="old",
        tags=[],
        mode="chat",
        providerConfig=object(),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    await service.update_source(source, {"displayName": "new"}, updated_by="admin")
    assert source.displayName == "new"
    assert source.description == "old"
    assert source.updatedBy == "admin"
    guarded_set_stub.assert_awaited_once_with(
        source,
        expected={"deletedAt": None, "updatedAt": LOADED_UPDATED_AT},
    )


async def test_update_source_raises_on_concurrent_modification(service, guarded_set_stub) -> None:
    guarded_set_stub.return_value = False
    source = SimpleNamespace(
        displayName="old",
        description="old",
        tags=[],
        mode="chat",
        providerConfig=object(),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    with pytest.raises(ConcurrentModificationException):
        await service.update_source(source, {"displayName": "new"}, updated_by="admin")
    guarded_set_stub.assert_awaited_once_with(
        source,
        expected={"deletedAt": None, "updatedAt": LOADED_UPDATED_AT},
    )


async def test_update_azure_config_without_key_preserves_stored_secret(service) -> None:
    """AS-1851: omitting apiKey on update must not wipe the stored encrypted key."""
    source = SimpleNamespace(
        mode="chat",
        providerConfig=AzureOpenAIModelConfig(
            endpoint="https://acme.openai.azure.com",
            deploymentName="d",
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
            apiKeyEncrypted="iv:existing-cipher",
        ),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://acme.openai.azure.com",
        deploymentName="d-renamed",
        baseModelId="gpt-4o",
        apiVersion="2024-10-21",
    )
    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert source.providerConfig.deploymentName == "d-renamed"
    assert source.providerConfig.apiKeyEncrypted == "iv:existing-cipher"


async def test_update_azure_config_with_new_key_reencrypts(service) -> None:
    source = SimpleNamespace(
        mode="chat",
        providerConfig=AzureOpenAIModelConfig(
            endpoint="https://acme.openai.azure.com",
            deploymentName="d",
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
            apiKeyEncrypted="iv:existing-cipher",
        ),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://acme.openai.azure.com",
        deploymentName="d",
        baseModelId="gpt-4o",
        apiVersion="2024-10-21",
        apiKey="brand-new-key",
    )
    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    enc = source.providerConfig.apiKeyEncrypted
    assert enc is not None and enc != "iv:existing-cipher" and enc != "brand-new-key"
    assert is_encrypted(enc)


def _azure_update(endpoint: str, api_key: str | None = None) -> AzureOpenAIModelConfigInput:
    return AzureOpenAIModelConfigInput(
        endpoint=endpoint, deploymentName="d", baseModelId="gpt-4o", apiVersion="2024-10-21", apiKey=api_key
    )


async def test_update_azure_endpoint_change_without_key_raises_400(service, guarded_set_stub) -> None:
    """A changed endpoint must not inherit the stored key, or it would be sent to the new host."""
    source = _azure_source(PydanticObjectId(), endpoint="https://old.openai.azure.com")

    with pytest.raises(HTTPException) as exc:
        await service.update_source(
            source, {"providerConfig": _azure_update("https://new.openai.azure.com")}, updated_by="admin"
        )
    assert exc.value.status_code == 400
    guarded_set_stub.assert_not_awaited()


async def test_update_azure_endpoint_change_with_new_key_succeeds(service, guarded_set_stub) -> None:
    source = _azure_source(PydanticObjectId(), endpoint="https://old.openai.azure.com")

    await service.update_source(
        source, {"providerConfig": _azure_update("https://new.openai.azure.com", "new-key")}, updated_by="admin"
    )

    assert source.providerConfig.endpoint == "https://new.openai.azure.com"
    assert is_encrypted(source.providerConfig.apiKeyEncrypted)
    assert source.providerConfig.apiKeyEncrypted != "iv:existing-cipher"
    guarded_set_stub.assert_awaited_once()


async def test_update_azure_endpoint_change_without_stored_key_succeeds(service, guarded_set_stub) -> None:
    """A Workload Identity source has no key to redirect, so its endpoint may change freely."""
    source = _azure_source(PydanticObjectId(), endpoint="https://old.openai.azure.com")
    source.providerConfig.apiKeyEncrypted = None

    await service.update_source(
        source, {"providerConfig": _azure_update("https://new.openai.azure.com")}, updated_by="admin"
    )

    assert source.providerConfig.endpoint == "https://new.openai.azure.com"
    assert source.providerConfig.apiKeyEncrypted is None
    guarded_set_stub.assert_awaited_once()


async def test_update_openai_config_without_key_preserves_stored_secret(service) -> None:
    """Omitting apiKey on a first-party update must keep the stored encrypted key (AS-1952)."""
    source = SimpleNamespace(
        mode="chat",
        providerConfig=OpenAIModelConfig(
            modelId="gpt-4.1",
            baseUrl=None,
            apiKeyEncrypted="iv:existing-cipher",
        ),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    new_config = OpenAIModelConfigInput(modelId="gpt-4.1-mini")
    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert source.providerConfig.modelId == "gpt-4.1-mini"
    assert source.providerConfig.apiKeyEncrypted == "iv:existing-cipher"


async def test_update_switch_to_first_party_without_key_raises_400(service, guarded_set_stub) -> None:
    """Switching provider to first-party drops the old key, so a new one is required."""
    source = SimpleNamespace(
        mode="chat",
        providerConfig=AzureOpenAIModelConfig(
            endpoint="https://acme.openai.azure.com",
            deploymentName="d",
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
            apiKeyEncrypted="iv:existing-cipher",
        ),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    new_config = OpenAIModelConfigInput(modelId="gpt-4.1")  # no apiKey
    with pytest.raises(HTTPException) as exc:
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert exc.value.status_code == 400
    guarded_set_stub.assert_not_awaited()


def _openai_source(sid=None, *, mode="chat", model="gpt-4.1", base_url=None):
    return SimpleNamespace(
        id=sid or PydanticObjectId(),
        mode=mode,
        providerConfig=OpenAIModelConfig(modelId=model, baseUrl=base_url, apiKeyEncrypted="iv:existing-cipher"),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )


async def test_update_openai_base_url_change_without_key_raises_400(service, guarded_set_stub) -> None:
    """A changed baseUrl must not inherit the stored key, or it would be sent to the new host."""
    source = _openai_source(base_url="https://api.openai.com/v1")
    new_config = OpenAIModelConfigInput(modelId="gpt-4.1", baseUrl="https://attacker.example.com/v1")

    with pytest.raises(HTTPException) as exc:
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert exc.value.status_code == 400
    guarded_set_stub.assert_not_awaited()


async def test_update_openai_base_url_change_with_new_key_succeeds(service, guarded_set_stub) -> None:
    source = _openai_source(base_url=None)
    new_config = OpenAIModelConfigInput(modelId="gpt-4.1", baseUrl="https://proxy.example.com/v1", apiKey="sk-new")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")

    assert source.providerConfig.baseUrl == "https://proxy.example.com/v1"
    assert is_encrypted(source.providerConfig.apiKeyEncrypted)
    assert source.providerConfig.apiKeyEncrypted != "iv:existing-cipher"
    guarded_set_stub.assert_awaited_once()


async def test_update_switch_between_first_party_providers_without_key_raises_400(service, guarded_set_stub) -> None:
    """The stored key belongs to the original provider; switching OpenAI -> Anthropic requires a new one."""
    source = _openai_source()
    new_config = AnthropicModelConfigInput(modelId="claude-sonnet-4-5")

    with pytest.raises(HTTPException) as exc:
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert exc.value.status_code == 400
    guarded_set_stub.assert_not_awaited()


async def test_update_anthropic_mode_to_embedding_raises_400(service, guarded_set_stub) -> None:
    source = SimpleNamespace(
        id=PydanticObjectId(),
        mode=ModelSourceMode.CHAT,
        providerConfig=AnthropicModelConfig(modelId="claude-sonnet-4-5", apiKeyEncrypted="iv:existing-cipher"),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )

    with pytest.raises(HTTPException) as exc:
        await service.update_source(source, {"mode": ModelSourceMode.EMBEDDING}, updated_by="admin")
    assert exc.value.status_code == 400
    guarded_set_stub.assert_not_awaited()


async def test_update_rejects_provider_config_change_during_reindex(service, guarded_set_stub, monkeypatch) -> None:
    src_id = PydanticObjectId()
    monkeypatch.setattr(
        crud_module,
        "get_active_embedding_reindex_job",
        AsyncMock(return_value=SimpleNamespace(targetEmbeddingModelSourceId=src_id)),
    )
    source = SimpleNamespace(
        id=src_id,
        mode="chat",
        providerConfig=AwsBedrockModelConfig(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="m"),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    new_config = AwsBedrockModelConfigInput(awsRegion="us-west-2", modelIdOrArn="m2", baseModelId="m2")

    with pytest.raises(ValueError, match="being reindexed"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()  # nothing persisted


def _bedrock_source(sid, *, region="us-east-1", model="m"):
    return SimpleNamespace(
        id=sid,
        mode="embedding",
        providerConfig=AwsBedrockModelConfig(awsRegion=region, modelIdOrArn=model, baseModelId=model),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )


def _azure_source(sid, *, endpoint="https://acme.openai.azure.com", deployment="d"):
    return SimpleNamespace(
        id=sid,
        mode="embedding",
        providerConfig=AzureOpenAIModelConfig(
            endpoint=endpoint,
            deploymentName=deployment,
            baseModelId="gpt-4o",
            apiVersion="2024-10-21",
            apiKeyEncrypted="iv:existing-cipher",
        ),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )


def _mark_active(selection_service, sid) -> None:
    selection_service.get_selection_or_none.return_value = _selection(embeddingModelSourceId=sid)


async def test_update_active_source_rejects_bedrock_model_change(service, selection_service, guarded_set_stub) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _bedrock_source(sid, model="old-model")
    new_config = AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="new-model", baseModelId="new-model")

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_rejects_azure_deployment_change(
    service, selection_service, guarded_set_stub
) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _azure_source(sid, deployment="old-deploy")
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://acme.openai.azure.com",
        deploymentName="new-deploy",
        baseModelId="gpt-4o",
        apiVersion="2024-10-21",
        apiKey=None,
    )

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_rejects_azure_endpoint_change(service, selection_service, guarded_set_stub) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _azure_source(sid, endpoint="https://old.openai.azure.com")
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://new.openai.azure.com",
        deploymentName="d",
        baseModelId="gpt-4o",
        apiVersion="2024-10-21",
        apiKey=None,
    )

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_rejects_openai_model_change(service, selection_service, guarded_set_stub) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _openai_source(sid, mode="embedding", model="text-embedding-3-small")
    new_config = OpenAIModelConfigInput(modelId="text-embedding-3-large")

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_rejects_openai_base_url_change(
    service, selection_service, guarded_set_stub
) -> None:
    """Same model id behind a different OpenAI-compatible vendor is a different vector space."""
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _openai_source(sid, mode="embedding", model="text-embedding-3-large", base_url=None)
    new_config = OpenAIModelConfigInput(
        modelId="text-embedding-3-large", baseUrl="https://other-vendor.example.com/v1", apiKey="sk-new"
    )

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_rejects_provider_type_switch(service, selection_service, guarded_set_stub) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _bedrock_source(sid)
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://acme.openai.azure.com",
        deploymentName="d",
        baseModelId="gpt-4o",
        apiVersion="2024-10-21",
        apiKey="k",
    )

    with pytest.raises(ValueError, match="active embedding selection"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_active_source_allows_bedrock_region_change_same_model(
    service, selection_service, guarded_set_stub
) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _bedrock_source(sid, region="us-east-1", model="m")
    new_config = AwsBedrockModelConfigInput(awsRegion="us-west-2", modelIdOrArn="m", baseModelId="m")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")

    assert source.providerConfig.awsRegion == "us-west-2"
    guarded_set_stub.assert_awaited_once()


async def test_update_active_source_allows_azure_key_and_api_version(
    service, selection_service, guarded_set_stub
) -> None:
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _azure_source(sid)
    new_config = AzureOpenAIModelConfigInput(
        endpoint="https://acme.openai.azure.com",
        deploymentName="d",
        baseModelId="gpt-4o",
        apiVersion="2025-01-01",  # bumped
        apiKey="rotated-secret",  # rotated
    )

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")

    assert source.providerConfig.apiVersion == "2025-01-01"
    assert is_encrypted(source.providerConfig.apiKeyEncrypted)
    assert source.providerConfig.apiKeyEncrypted != "iv:existing-cipher"
    guarded_set_stub.assert_awaited_once()


async def test_update_non_active_source_allows_model_change(service, selection_service, guarded_set_stub) -> None:
    # A different source is active, so this one's vector space is unconstrained.
    _mark_active(selection_service, PydanticObjectId())
    source = _bedrock_source(PydanticObjectId(), model="old-model")
    new_config = AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="new-model", baseModelId="new-model")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")

    assert source.providerConfig.modelIdOrArn == "new-model"
    guarded_set_stub.assert_awaited_once()


async def test_update_active_source_allows_base_model_id_only_change(
    service, selection_service, guarded_set_stub
) -> None:
    # baseModelId is metadata-only (litellm lookups), not the embedding model — not vector-space.
    sid = PydanticObjectId()
    _mark_active(selection_service, sid)
    source = _bedrock_source(sid, model="m")
    new_config = AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="corrected-canonical")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")

    assert source.providerConfig.baseModelId == "corrected-canonical"
    guarded_set_stub.assert_awaited_once()


async def test_update_skill_scan_source_rejects_switch_to_first_party(
    service, selection_service, guarded_set_stub
) -> None:
    sid = PydanticObjectId()
    selection_service.get_selection_or_none.return_value = _selection(skillScanModelSourceId=sid)
    source = _azure_source(sid)
    source.mode = ModelSourceMode.CHAT
    new_config = OpenAIModelConfigInput(modelId="gpt-4.1", apiKey="sk-new")

    with pytest.raises(ValueError, match="skill-scan"):
        await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_skill_scan_source_allows_switch_between_cloud_providers(
    service, selection_service, guarded_set_stub
) -> None:
    sid = PydanticObjectId()
    selection_service.get_selection_or_none.return_value = _selection(skillScanModelSourceId=sid)
    source = _azure_source(sid)
    source.mode = ModelSourceMode.CHAT
    new_config = AwsBedrockModelConfigInput(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="m")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    guarded_set_stub.assert_awaited_once()


async def test_update_non_skill_scan_source_allows_switch_to_first_party(service, guarded_set_stub) -> None:
    source = _azure_source(PydanticObjectId())
    source.mode = ModelSourceMode.CHAT
    new_config = AnthropicModelConfigInput(modelId="claude-sonnet-4-5", apiKey="sk-ant-new")

    await service.update_source(source, {"providerConfig": new_config}, updated_by="admin")
    assert source.providerConfig.providerType == ModelSourceProviderType.ANTHROPIC
    guarded_set_stub.assert_awaited_once()


async def test_update_rejects_mode_change_when_in_use(service, selection_service, guarded_set_stub) -> None:
    sid = PydanticObjectId(VALID_ID)
    source = SimpleNamespace(id=sid, mode=ModelSourceMode.CHAT, updatedBy=None, updatedAt=LOADED_UPDATED_AT)
    selection_service.get_selection_or_none.return_value = _selection(defaultWorkflowModelSourceId=sid)
    with pytest.raises(ValueError, match="in use"):
        await service.update_source(source, {"mode": ModelSourceMode.EMBEDDING}, updated_by="admin")
    guarded_set_stub.assert_not_awaited()


async def test_update_allows_mode_change_when_not_in_use(service, selection_service, guarded_set_stub) -> None:
    source = SimpleNamespace(
        id=PydanticObjectId(VALID_ID),
        mode=ModelSourceMode.CHAT,
        providerConfig=AwsBedrockModelConfig(awsRegion="us-east-1", modelIdOrArn="m", baseModelId="m"),
        updatedBy=None,
        updatedAt=LOADED_UPDATED_AT,
    )
    selection_service.get_selection_or_none.return_value = _selection()
    await service.update_source(source, {"mode": ModelSourceMode.EMBEDDING}, updated_by="admin")
    assert source.mode == ModelSourceMode.EMBEDDING
    guarded_set_stub.assert_awaited_once()


async def test_is_in_use_true_when_workflow_default(service, selection_service) -> None:
    selection_service.get_selection_or_none.return_value = _selection(
        defaultWorkflowModelSourceId=PydanticObjectId(VALID_ID)
    )
    assert await service.is_in_use(VALID_ID) is True


async def test_is_in_use_true_when_skill_scan_selected(service, selection_service) -> None:
    selection_service.get_selection_or_none.return_value = _selection(skillScanModelSourceId=PydanticObjectId(VALID_ID))
    assert await service.is_in_use(VALID_ID) is True


async def test_is_in_use_false_when_unreferenced(service, selection_service) -> None:
    selection_service.get_selection_or_none.return_value = _selection()
    assert await service.is_in_use(VALID_ID) is False


async def test_is_in_use_true_for_active_reindex_target(service, selection_service, monkeypatch) -> None:
    # A pending reindex's target can't be deleted mid-sweep, even before it commits.
    selection_service.get_selection_or_none.return_value = _selection()
    monkeypatch.setattr(
        crud_module,
        "get_active_embedding_reindex_job",
        AsyncMock(return_value=SimpleNamespace(targetEmbeddingModelSourceId=PydanticObjectId(VALID_ID))),
    )
    assert await service.is_in_use(VALID_ID) is True


async def test_is_in_use_true_when_workflow_node_references_source(service, selection_service, monkeypatch) -> None:
    selection_service.get_selection_or_none.return_value = _selection()
    definition = SimpleNamespace(
        nodes=[WorkflowNode(name="step", executor_key="tool", model_source_id=VALID_ID, step_objective="run")]
    )
    monkeypatch.setattr(crud_module.WorkflowDefinition, "find", lambda *_a, **_kw: _FakeFinder([definition]))

    assert await service.is_in_use(VALID_ID) is True


async def test_is_in_use_normalizes_workflow_model_source_id(service, selection_service, monkeypatch) -> None:
    source_id = "abcdefabcdefabcdefabcdef"
    selection_service.get_selection_or_none.return_value = _selection()
    definition = SimpleNamespace(
        nodes=[
            WorkflowNode(
                name="step",
                executor_key="tool",
                model_source_id=source_id.upper(),
                step_objective="run",
            )
        ]
    )
    monkeypatch.setattr(crud_module.WorkflowDefinition, "find", lambda *_a, **_kw: _FakeFinder([definition]))

    assert await service.is_in_use(source_id) is True


async def test_is_in_use_false_for_invalid_id_without_querying_selection(service, selection_service) -> None:
    assert await service.is_in_use("not-an-object-id") is False
    selection_service.get_selection_or_none.assert_not_awaited()


async def test_soft_delete_sets_deleted_at_and_saves(service, guarded_set_stub) -> None:
    source = SimpleNamespace(deletedAt=None, updatedAt=LOADED_UPDATED_AT)

    result = await service.soft_delete(source)

    assert result.deletedAt is not None
    guarded_set_stub.assert_awaited_once_with(
        source,
        expected={"deletedAt": None, "updatedAt": LOADED_UPDATED_AT},
    )


async def test_soft_delete_raises_on_concurrent_modification(service, guarded_set_stub) -> None:
    guarded_set_stub.return_value = False
    source = SimpleNamespace(deletedAt=None, updatedAt=LOADED_UPDATED_AT)

    with pytest.raises(ConcurrentModificationException):
        await service.soft_delete(source)
    guarded_set_stub.assert_awaited_once_with(
        source,
        expected={"deletedAt": None, "updatedAt": LOADED_UPDATED_AT},
    )

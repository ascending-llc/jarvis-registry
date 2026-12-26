from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from registry.core import vector_backend
from registry_pkgs.vector.config.config import (
    BackendConfig,
    BedrockEmbeddingConfig,
    RerankConfig,
    WeaviateConfig,
)
from registry_pkgs.vector.enum.enums import EmbeddingProvider, VectorStoreType


def _settings():
    return SimpleNamespace(
        vector_config=SimpleNamespace(vector_store_type="weaviate"),
        encryption_key=b"key",
    )


async def test_no_selection_falls_back_to_vector_config(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(vector_backend, "get_model_gateway_selection", AsyncMock(return_value=None))
    monkeypatch.setattr(vector_backend.BackendConfig, "from_vector_config", classmethod(lambda cls, cfg: sentinel))

    result = await vector_backend.resolve_vector_backend_config(_settings())

    assert result is sentinel


async def test_selection_with_missing_source_at_generation_0_falls_back(monkeypatch):
    # No generation committed yet -> a missing source falls back to the legacy vector_config.
    sentinel = object()
    monkeypatch.setattr(
        vector_backend,
        "get_model_gateway_selection",
        AsyncMock(return_value=SimpleNamespace(embeddingModelSourceId="abc", embeddingCollectionGeneration=None)),
    )
    monkeypatch.setattr(vector_backend.ModelSource, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(vector_backend.BackendConfig, "from_vector_config", classmethod(lambda cls, cfg: sentinel))

    result = await vector_backend.resolve_vector_backend_config(_settings())

    assert result is sentinel


async def test_missing_source_with_committed_generation_raises(monkeypatch):
    # Fail-hard: a committed generation whose source is gone must not be paired with the legacy
    # model — refuse to start rather than serve a mismatched vector space.
    monkeypatch.setattr(
        vector_backend,
        "get_model_gateway_selection",
        AsyncMock(return_value=SimpleNamespace(embeddingModelSourceId="abc", embeddingCollectionGeneration="gen9")),
    )
    monkeypatch.setattr(vector_backend.ModelSource, "get", AsyncMock(return_value=None))

    with pytest.raises(RuntimeError, match="gen9"):
        await vector_backend.resolve_vector_backend_config(_settings())


async def test_selection_builds_backend_and_passes_generation_through(monkeypatch):
    model_source = SimpleNamespace(deletedAt=None)
    monkeypatch.setattr(
        vector_backend,
        "get_model_gateway_selection",
        AsyncMock(return_value=SimpleNamespace(embeddingModelSourceId="abc", embeddingCollectionGeneration="gen7")),
    )
    monkeypatch.setattr(vector_backend.ModelSource, "get", AsyncMock(return_value=model_source))

    weaviate = WeaviateConfig(type=VectorStoreType.WEAVIATE, host="h", port=8080)
    bedrock = BedrockEmbeddingConfig(provider=EmbeddingProvider.AWS_BEDROCK, region="us-east-1", model="titan")
    monkeypatch.setattr(vector_backend, "build_vector_store_config", lambda _cfg: weaviate)
    monkeypatch.setattr(vector_backend, "embedding_config_from_model_source", lambda _s, *, encryption_key: bedrock)
    monkeypatch.setattr(RerankConfig, "from_vector_config", classmethod(lambda cls, cfg: RerankConfig()))

    result = await vector_backend.resolve_vector_backend_config(_settings())

    assert isinstance(result, BackendConfig)
    assert result.embedding_model_config is bedrock
    assert result.vector_store_config is weaviate
    # The active generation flows into the backend config so the pod comes up on the right collections.
    assert result.collection_generation == "gen7"


def test_build_backend_config_from_model_source_assembles_all_three_parts(monkeypatch):
    weaviate = WeaviateConfig(type=VectorStoreType.WEAVIATE, host="h", port=8080)
    bedrock = BedrockEmbeddingConfig(provider=EmbeddingProvider.AWS_BEDROCK, region="us-east-1", model="titan")
    monkeypatch.setattr(vector_backend, "build_vector_store_config", lambda _cfg: weaviate)
    captured = {}
    monkeypatch.setattr(
        vector_backend,
        "embedding_config_from_model_source",
        lambda source, *, encryption_key: captured.update(source=source, key=encryption_key) or bedrock,
    )
    monkeypatch.setattr(RerankConfig, "from_vector_config", classmethod(lambda cls, cfg: RerankConfig()))
    model_source = SimpleNamespace(deletedAt=None)

    result = vector_backend.build_backend_config_from_model_source(
        model_source, SimpleNamespace(vector_store_type="weaviate"), encryption_key=b"key"
    )

    assert isinstance(result, BackendConfig)
    assert result.vector_store_config is weaviate
    assert result.embedding_model_config is bedrock
    assert captured == {"source": model_source, "key": b"key"}


async def test_smoke_test_embedding_model_embeds_a_probe(monkeypatch):
    embedded = []
    embedding = SimpleNamespace(embed_query=lambda text: embedded.append(text) or [0.0])
    monkeypatch.setattr(
        vector_backend,
        "build_backend_config_from_model_source",
        lambda *a, **k: object(),
    )
    monkeypatch.setattr(vector_backend.VectorStoreFactory, "_create_embedding", classmethod(lambda cls, cfg: embedding))

    await vector_backend.smoke_test_embedding_model(SimpleNamespace(), SimpleNamespace(), encryption_key=b"key")

    assert embedded == ["healthcheck"]


async def test_smoke_test_embedding_model_propagates_failure(monkeypatch):
    def _boom(_text):
        raise RuntimeError("bad credentials")

    monkeypatch.setattr(vector_backend, "build_backend_config_from_model_source", lambda *a, **k: object())
    monkeypatch.setattr(
        vector_backend.VectorStoreFactory,
        "_create_embedding",
        classmethod(lambda cls, cfg: SimpleNamespace(embed_query=_boom)),
    )

    with pytest.raises(RuntimeError, match="bad credentials"):
        await vector_backend.smoke_test_embedding_model(SimpleNamespace(), SimpleNamespace(), encryption_key=b"key")


def test_settings_projects_weaviate_grpc_tls_and_timeout_fields(monkeypatch):
    from registry.core.config import Settings

    monkeypatch.setenv("WEAVIATE_HOST", "wv.internal")
    monkeypatch.setenv("WEAVIATE_PORT", "8443")
    monkeypatch.setenv("WEAVIATE_GRPC_PORT", "50443")
    monkeypatch.setenv("WEAVIATE_HTTP_SECURE", "true")
    monkeypatch.setenv("WEAVIATE_GRPC_SECURE", "true")
    monkeypatch.setenv("WEAVIATE_INIT_TIMEOUT", "15")
    monkeypatch.setenv("WEAVIATE_QUERY_TIMEOUT", "45")
    monkeypatch.setenv("WEAVIATE_INSERT_TIMEOUT", "180")

    s = Settings()
    vc = s.vector_config
    assert vc.weaviate_host == "wv.internal"
    assert vc.weaviate_port == 8443
    assert vc.weaviate_grpc_port == 50443
    assert vc.weaviate_http_secure is True
    assert vc.weaviate_grpc_secure is True
    assert vc.weaviate_init_timeout == 15
    assert vc.weaviate_query_timeout == 45
    assert vc.weaviate_insert_timeout == 180

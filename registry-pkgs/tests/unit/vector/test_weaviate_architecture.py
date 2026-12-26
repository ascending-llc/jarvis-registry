"""Unit tests for the Weaviate v4 backend and shared vector core abstractions."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from langchain_core.documents import Document

from registry_pkgs.core.config import VectorConfig
from registry_pkgs.vector.backends.weaviate import (
    WeaviateClientManager,
    WeaviateCollectionAdmin,
    WeaviateFilterTranslator,
)
from registry_pkgs.vector.backends.weaviate.admin import extract_weaviate_vector
from registry_pkgs.vector.backends.weaviate_store import WeaviateStore
from registry_pkgs.vector.config.config import WeaviateConfig
from registry_pkgs.vector.core.filters import normalize_filter, parse_dict_filter
from registry_pkgs.vector.enum.enums import EmbeddingProvider, SearchType
from registry_pkgs.vector.exceptions import RepositoryError
from registry_pkgs.vector.repositories.a2a_agent_repository import A2AAgentRepository


def _make_store() -> tuple[WeaviateStore, MagicMock, MagicMock]:
    embedding = MagicMock()
    embedding.embed_documents.side_effect = lambda texts: [[0.5, 0.5] for _ in texts]
    embedding.embed_query.return_value = [0.5, 0.5]
    store = WeaviateStore(
        embedding=embedding,
        config={"host": "weaviate.internal", "port": 8080, "grpc_port": 50051},
    )
    client = MagicMock(name="weaviate_client")
    collection = MagicMock(name="weaviate_collection")
    client.collections.get.return_value = collection
    client.collections.exists.return_value = True
    collection.data.insert_many.return_value = SimpleNamespace(has_errors=False, errors={})
    store._client = client
    return store, client, collection


@pytest.mark.parametrize(
    "bad_filter",
    [
        {"server_id": []},
        {"server_id": {"$in": []}},
        {"server_id": {}},
        {"server_id": {"$regex": "foo"}},
        {"$and": []},
        {"$or": []},
        {"$and": [{}]},
        {"$and": [{"enabled": True}, {"tags": []}]},
        {"$not": {"enabled": True}},
        "not-a-dict-or-filter",
    ],
)
def test_normalize_filters_fails_closed_on_invalid_inputs(bad_filter) -> None:
    translator = WeaviateFilterTranslator()
    with pytest.raises(ValueError):
        normalize_filter(bad_filter, translator)


def test_parse_dict_filter_returns_none_for_empty_dict() -> None:
    assert parse_dict_filter({}) is None
    assert normalize_filter(None, WeaviateFilterTranslator()) is None
    assert normalize_filter({}, WeaviateFilterTranslator()) is None


def test_weaviate_filter_translator_combines_sibling_keys_with_or() -> None:
    result = normalize_filter(
        {
            "enabled": True,
            "$or": [{"server_id": "s1"}, {"server_id": "s2"}],
        },
        WeaviateFilterTranslator(),
    )
    assert len(result.filters) == 2
    targets = {getattr(f, "target", None) for f in result.filters}
    assert "enabled" in targets
    or_nodes = [f for f in result.filters if hasattr(f, "filters")]
    assert len(or_nodes) == 1
    assert {getattr(f, "target", None) for f in or_nodes[0].filters} == {"server_id"}


def test_weaviate_filter_translator_supports_all_comparison_operators() -> None:
    result = normalize_filter(
        {
            "a": {"$eq": 1, "$ne": 2, "$gt": 0, "$gte": 1, "$lt": 10, "$lte": 9},
            "b": {"$in": ["x", "y"]},
        },
        WeaviateFilterTranslator(),
    )
    assert result is not None
    assert len(result.filters) == 2


@pytest.mark.parametrize(
    "provider",
    [EmbeddingProvider.AWS_BEDROCK, EmbeddingProvider.AZURE_OPENAI, EmbeddingProvider.OPENAI],
)
def test_get_vectorizer_config_always_returns_none_for_byov(provider: EmbeddingProvider) -> None:
    store = WeaviateStore(
        embedding=MagicMock(),
        config={"embedding_provider": provider},
        embedding_config={"region": "us-east-1", "model": "titan"},
    )
    vec_cfg = store.get_vectorizer_config()
    assert vec_cfg.name is None
    assert vec_cfg.vectorizer.vectorizer.value == "none"


def test_extract_weaviate_vector_supports_default_and_single_named_vector() -> None:
    assert extract_weaviate_vector({"default": [1.0, 2.0]}) == [1.0, 2.0]
    assert extract_weaviate_vector({"content_vec": [3.0, 4.0]}) == [3.0, 4.0]
    assert extract_weaviate_vector({"v1": [1.0], "v2": [2.0]}) is None
    assert extract_weaviate_vector({}) is None
    assert extract_weaviate_vector(None) is None


def test_add_documents_embeds_and_inserts_via_insert_many_and_raises_on_errors() -> None:
    store, _, collection = _make_store()
    store._stores["TestCol"] = MagicMock()
    doc_id = str(UUID(int=1))

    docs = [Document(id=doc_id, page_content="hello", metadata={"tag": "a", "content": "stale"})]
    assert store.add_documents(docs, collection_name="TestCol") == [doc_id]
    collection.data.insert_many.assert_called_once()
    inserted = collection.data.insert_many.call_args.args[0]
    assert len(inserted) == 1
    assert str(inserted[0].uuid) == doc_id
    assert inserted[0].vector == [0.5, 0.5]
    assert inserted[0].properties == {"tag": "a", "content": "hello"}

    collection.data.insert_many.return_value = SimpleNamespace(
        has_errors=True,
        errors={0: SimpleNamespace(original_uuid=doc_id, message="schema mismatch")},
    )
    with pytest.raises(RuntimeError, match="Weaviate batch insert failed for 1 object"):
        store.add_documents(docs, collection_name="TestCol")


def test_add_documents_chunks_over_100_objects_and_serializes_datetimes() -> None:
    import datetime

    store, _, collection = _make_store()
    store._stores["TestCol"] = MagicMock()
    ts = datetime.datetime(2026, 12, 25, 12, 0, 0, tzinfo=datetime.UTC)
    docs = [
        Document(id=str(UUID(int=i + 1)), page_content=f"doc {i}", metadata={"ts": ts, "dates": [ts]})
        for i in range(105)
    ]

    ids = store.add_documents(docs, collection_name="TestCol")

    assert len(ids) == 105
    assert collection.data.insert_many.call_count == 2
    chunk1 = collection.data.insert_many.call_args_list[0].args[0]
    chunk2 = collection.data.insert_many.call_args_list[1].args[0]
    assert len(chunk1) == 100
    assert len(chunk2) == 5
    assert chunk1[0].properties["ts"] == ts.isoformat()
    assert chunk1[0].properties["dates"] == [ts.isoformat()]


def test_hybrid_and_near_vector_delegate_to_langchain_vector_store_and_attach_scores() -> None:
    store, _, _ = _make_store()
    doc_id = str(UUID(int=7))
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search_with_relevance_scores.return_value = [
        (Document(page_content="tool", metadata={"uuid": doc_id, "server_id": "s1"}), 0.88)
    ]
    store._stores["TestCol"] = fake_lc_store

    docs = store.search("find tool", collection_name="TestCol")
    assert len(docs) == 1
    assert docs[0].id == doc_id
    assert docs[0].metadata["_score"] == 0.88
    assert "uuid" not in docs[0].metadata
    assert fake_lc_store.similarity_search_with_relevance_scores.call_args.kwargs["alpha"] == 0.5

    fake_lc_store.similarity_search_with_relevance_scores.reset_mock()
    store.search("find tool", search_type=SearchType.SIMILARITY_STORE, collection_name="TestCol")
    assert fake_lc_store.similarity_search_with_relevance_scores.call_args.kwargs["alpha"] == 1.0


def test_as_retriever_returns_langchain_retriever() -> None:
    store, _, _ = _make_store()
    fake_lc_store = MagicMock()
    fake_retriever = MagicMock()
    fake_lc_store.as_retriever.return_value = fake_retriever
    store._stores["TestCol"] = fake_lc_store

    assert store.as_retriever("TestCol", search_kwargs={"k": 5}) is fake_retriever
    fake_lc_store.as_retriever.assert_called_once_with(search_kwargs={"k": 5})


def test_get_by_ids_batches_into_single_fetch_objects_by_ids_call() -> None:
    store, _, collection = _make_store()
    id1, id2 = str(UUID(int=1)), str(UUID(int=2))
    collection.query.fetch_objects_by_ids.return_value = SimpleNamespace(
        objects=[
            SimpleNamespace(uuid=UUID(id1), properties={"content": "a"}),
            SimpleNamespace(uuid=UUID(id2), properties={"content": "b"}),
        ]
    )

    docs = store.get_by_ids([id1, id2], collection_name="TestCol")

    assert [d.id for d in docs] == [id1, id2]
    collection.query.fetch_objects_by_ids.assert_called_once_with([id1, id2], limit=2)
    collection.query.fetch_object_by_id.assert_not_called()


def test_list_collections_handles_non_dict_return_and_never_returns_none() -> None:
    store, client, _ = _make_store()
    client.collections.list_all.return_value = ["ColA", "ColB"]
    assert store.list_collections() == ["ColA", "ColB"]

    client.collections.list_all.return_value = None
    assert store.list_collections() == []


def test_client_manager_is_thread_safe_and_uses_connect_to_custom() -> None:
    manager = WeaviateClientManager(
        {
            "host": "weaviate.prod.local",
            "port": 443,
            "grpc_port": 50051,
            "http_secure": True,
            "grpc_secure": True,
            "api_key": "secret",
            "query_timeout": 45,
        }
    )
    fake_client = MagicMock()
    fake_client.is_ready.return_value = True

    with patch("weaviate.connect_to_custom", return_value=fake_client) as connect_mock:
        with ThreadPoolExecutor(max_workers=8) as pool:
            clients = list(pool.map(lambda _: manager.get_client(), range(8)))

    assert all(c is fake_client for c in clients)
    assert manager.is_ready() is True
    connect_mock.assert_called_once()
    kwargs = connect_mock.call_args.kwargs
    assert kwargs["http_host"] == "weaviate.prod.local"
    assert kwargs["http_port"] == 443
    assert kwargs["http_secure"] is True
    assert kwargs["grpc_secure"] is True


def test_weaviate_config_parses_grpc_and_tls_fields() -> None:
    vc = VectorConfig(
        weaviate_host="wv.example.com",
        weaviate_port=8443,
        weaviate_grpc_port=50443,
        weaviate_http_secure=True,
        weaviate_grpc_secure=True,
        weaviate_query_timeout=45,
    )
    cfg = WeaviateConfig.from_vector_config(vc)
    assert cfg.grpc_port == 50443
    assert cfg.http_secure is True
    assert cfg.grpc_secure is True
    assert cfg.query_timeout == 45


def test_repository_delete_uses_entity_id_property_for_a2a_agent() -> None:
    store, _, collection = _make_store()
    doc_id = UUID(int=10)
    collection.query.fetch_objects.return_value = SimpleNamespace(
        objects=[SimpleNamespace(uuid=doc_id, properties={"content": "agent", "agent_id": "agent-1"})]
    )
    fake_lc_store = MagicMock()
    fake_lc_store.delete.return_value = True
    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)
    store._stores[repo.collection] = fake_lc_store

    assert repo.delete("agent-1", is_server_id=True) is True
    filter_used = collection.query.fetch_objects.call_args.kwargs["filters"]
    assert filter_used.target == "agent_id"
    fake_lc_store.delete.assert_called_once_with([str(doc_id)])


def test_repository_save_wraps_weaviate_batch_failure_in_repository_error() -> None:
    store, _, collection = _make_store()
    store._stores["A2AAgent"] = MagicMock()
    collection.data.insert_many.return_value = SimpleNamespace(
        has_errors=True,
        errors={0: SimpleNamespace(original_uuid="u1", message="schema mismatch")},
    )

    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)
    entity = SimpleNamespace(
        to_documents=lambda: [Document(id=str(UUID(int=1)), page_content="x", metadata={})],
    )

    with pytest.raises(RepositoryError, match="Failed to save A2AAgent"):
        repo.save(entity)


def test_weaviate_admin_protocol_check() -> None:
    from registry_pkgs.vector.core.protocols import FilterTranslator, KeywordSearchable, VectorCollectionAdmin

    admin = WeaviateCollectionAdmin(get_client=MagicMock())
    assert isinstance(WeaviateFilterTranslator(), FilterTranslator)
    assert isinstance(admin, VectorCollectionAdmin)
    assert isinstance(admin, KeywordSearchable)


def test_read_search_never_creates_missing_collection() -> None:
    """Read queries on an absent collection return [] without creating it."""
    store, client, _ = _make_store()
    client.collections.exists.return_value = False

    assert store.hybrid_search("q", collection_name="MissingCol") == []
    assert store.near_vector("q", collection_name="MissingCol") == []
    assert store.similarity_search("q", collection_name="MissingCol") == []
    client.collections.create.assert_not_called()


def test_hybrid_search_falls_back_to_near_vector_on_langchain_query_value_error() -> None:
    """Hybrid search falls back to near_vector on LangChain ValueError while invalid filters still fail-closed."""
    store, _, _ = _make_store()
    doc_id = str(UUID(int=99))
    fake_lc_store = MagicMock()

    def search_side_effect(query, *, k, alpha, **kwargs):
        if alpha < 1.0:
            raise ValueError("Error during query: hybrid unavailable")
        return [(Document(page_content="fallback", metadata={"uuid": doc_id}), 0.77)]

    fake_lc_store.similarity_search_with_relevance_scores.side_effect = search_side_effect
    store._stores["TestCol"] = fake_lc_store

    docs = store.hybrid_search("find", collection_name="TestCol")
    assert len(docs) == 1
    assert docs[0].id == doc_id
    assert docs[0].metadata["_score"] == 0.77

    # Invalid filter still raises ValueError immediately without invoking the store.
    fake_lc_store.similarity_search_with_relevance_scores.reset_mock()
    with pytest.raises(ValueError, match="Empty list"):
        store.hybrid_search("find", filters={"server_id": []}, collection_name="TestCol")
    fake_lc_store.similarity_search_with_relevance_scores.assert_not_called()


def test_add_documents_runs_concurrent_embeddings_without_global_lock() -> None:
    """Concurrent add_documents calls embed in parallel and inspect independent insert_many responses."""
    import threading

    store, _, collection = _make_store()
    store._stores["TestCol"] = MagicMock()
    barrier = threading.Barrier(2, timeout=2.0)

    def parallel_embed(texts: list[str]) -> list[list[float]]:
        barrier.wait()  # Would deadlock if a global lock serialized embed_documents calls.
        return [[0.5, 0.5] for _ in texts]

    store.embedding.embed_documents.side_effect = parallel_embed

    docs = [
        Document(id=str(UUID(int=1)), page_content="a", metadata={}),
        Document(id=str(UUID(int=2)), page_content="b", metadata={}),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda d: store.add_documents([d], collection_name="TestCol"), docs))

    assert results == [[docs[0].id], [docs[1].id]]
    assert collection.data.insert_many.call_count == 2


def test_normalize_filters_supports_native_filter_inside_logical_group() -> None:
    """Pre-built native Weaviate Filter objects inside $and/$or are preserved."""
    from weaviate.classes.query import Filter

    native = Filter.by_property("a").equal(1)
    combined = normalize_filter({"$and": [native, {"b": 2}]}, WeaviateFilterTranslator())
    assert len(combined.filters) == 2
    assert combined.filters[0] is native


def test_weaviate_config_rejects_non_positive_timeouts() -> None:
    """Timeout fields must be strictly positive."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        VectorConfig(weaviate_query_timeout=0)
    with pytest.raises(ValidationError):
        WeaviateConfig(type="weaviate", host="h", port=8080, insert_timeout=-1)


def test_close_delegates_through_admin_to_client_manager() -> None:
    """Closing the store closes the underlying client via admin."""
    store, client, _ = _make_store()
    store.close()
    client.close.assert_called_once()
    assert store._client is None


@pytest.mark.asyncio
async def test_ensure_collection_does_not_poison_known_properties_cache_on_schema_failure() -> None:
    """A failure during ensure_filterable_properties does not cache unverified properties as present."""
    store, client, collection = _make_store()
    collection.config.get.side_effect = RuntimeError("schema unavailable")
    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)

    await repo.ensure_collection()
    # Property was never verified present, so _acollection_has_property must still report False.
    assert await repo._acollection_has_property("agent_id") is False

    # Once Weaviate recovers and reports the property, it is verified and then cached.
    collection.config.get.side_effect = None
    collection.config.get.return_value = SimpleNamespace(properties=[SimpleNamespace(name="agent_id")])
    assert await repo._acollection_has_property("agent_id") is True
    call_count_after_first = collection.config.get.call_count
    assert await repo._acollection_has_property("agent_id") is True
    assert collection.config.get.call_count == call_count_after_first


@pytest.mark.asyncio
async def test_acollection_has_property_runs_off_event_loop_on_cache_miss() -> None:
    """Cold-cache property lookup runs in a worker thread rather than on the event loop."""
    import threading

    main_thread = threading.get_ident()
    observed_threads: list[int] = []

    store, _, _ = _make_store()

    def record_has_property(col: str, prop: str) -> bool:
        observed_threads.append(threading.get_ident())
        return True

    store.has_property = record_has_property
    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)

    assert await repo._acollection_has_property("agent_id") is True
    assert observed_threads and all(tid != main_thread for tid in observed_threads)


def test_weaviate_config_rejects_whitespace_only_host() -> None:
    """Whitespace-only weaviate_host is rejected."""
    with pytest.raises(ValueError, match="weaviate_host must be set"):
        WeaviateConfig.from_vector_config(VectorConfig(weaviate_host="   "))


def test_repository_delete_propagates_false_when_backend_delete_fails() -> None:
    """Repository.delete returns False when the adapter delete fails."""
    store, _, _ = _make_store()
    fake_lc_store = MagicMock()
    fake_lc_store.delete.return_value = False
    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)
    store._stores[repo.collection] = fake_lc_store

    assert repo.delete(str(UUID(int=1)), is_server_id=False) is False


def test_repository_bulk_save_handles_to_documents_failure_without_double_raising() -> None:
    """bulk_save records failures without re-invoking a failing to_documents()."""
    store, _, _ = _make_store()
    db_client = SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)

    bad_instance = MagicMock()
    bad_instance.to_documents.side_effect = RuntimeError("serialization boom")

    result = repo.bulk_save([bad_instance])
    assert result.total == 1
    assert result.successful == 0
    assert result.failed == 1
    bad_instance.to_documents.assert_called_once()


def test_near_text_uses_client_side_near_vector_on_byov_store() -> None:
    """SearchType.NEAR_TEXT must route to client-side near_vector (alpha=1.0), never server near_text."""
    store, _, collection = _make_store()
    doc_id = str(UUID(int=42))
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search_with_relevance_scores.return_value = [
        (Document(page_content="calc", metadata={"uuid": doc_id}), 0.82)
    ]
    store._stores["TestCol"] = fake_lc_store

    docs = store.search("calculator", search_type=SearchType.NEAR_TEXT, k=3, collection_name="TestCol")

    assert len(docs) == 1
    assert docs[0].id == doc_id
    assert docs[0].metadata["_score"] == 0.82
    assert fake_lc_store.similarity_search_with_relevance_scores.call_args.kwargs["alpha"] == 1.0
    collection.query.near_text.assert_not_called()


def test_bm25_search_normalizes_unbounded_scores_and_handles_missing_collection() -> None:
    """BM25 scores [0, +inf) map monotonically to [0, 1); missing collections return []."""
    store, client, collection = _make_store()
    id1, id2, id3 = UUID(int=1), UUID(int=2), UUID(int=3)
    collection.query.bm25.return_value = SimpleNamespace(
        objects=[
            SimpleNamespace(uuid=id1, properties={"content": "add"}, metadata=SimpleNamespace(score=6.5689)),
            SimpleNamespace(uuid=id2, properties={"content": "mul"}, metadata=SimpleNamespace(score=3.0567)),
            SimpleNamespace(uuid=id3, properties={"content": "zero"}, metadata=SimpleNamespace(score=0.0)),
        ]
    )

    docs = store.search("add numbers", search_type=SearchType.BM25, k=3, collection_name="TestCol")
    scores = [d.metadata["_score"] for d in docs]
    assert all(0.0 <= s < 1.0 for s in scores)
    assert scores[0] > scores[1] > scores[2] == 0.0
    assert pytest.approx(scores[0], rel=1e-4) == 6.5689 / 7.5689
    assert pytest.approx(scores[1], rel=1e-4) == 3.0567 / 4.0567

    client.collections.exists.return_value = False
    assert store.search("add numbers", search_type=SearchType.BM25, k=3, collection_name="MissingCol") == []


def test_hybrid_relevance_score_fn_preserves_higher_is_better_order() -> None:
    """WeaviateVectorStore returns higher-is-better hybrid scores; relevance_score_fn must not invert them."""
    assert WeaviateStore.hybrid_relevance_score_fn(0.95) > WeaviateStore.hybrid_relevance_score_fn(0.25)
    assert WeaviateStore.hybrid_relevance_score_fn(0.95) == 0.95
    assert WeaviateStore.hybrid_relevance_score_fn(-0.1) == 0.0
    assert WeaviateStore.hybrid_relevance_score_fn(1.2) == 1.0
    assert WeaviateStore.hybrid_relevance_score_fn(float("nan")) == 0.0
    assert WeaviateStore.hybrid_relevance_score_fn(float("inf")) == 0.0
    assert WeaviateStore.hybrid_relevance_score_fn(None) == 0.0
    assert WeaviateStore.hybrid_relevance_score_fn(True) == 0.0


def test_rerank_disabled_and_fallback_preserve_non_zero_scores_through_repository() -> None:
    """When rerank is disabled or raises, Repository results retain ordered non-zero relevance_score."""
    store, _, _ = _make_store()
    store.rerank_config = {"enabled": False}
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search_with_relevance_scores.return_value = [
        (
            Document(
                page_content="Calculator Agent",
                metadata={"uuid": str(UUID(int=1)), "agent_id": "a1", "agent_name": "calc", "entity_type": "agent"},
            ),
            0.84,
        ),
        (
            Document(
                page_content="Weather Agent",
                metadata={"uuid": str(UUID(int=2)), "agent_id": "a2", "agent_name": "weather", "entity_type": "agent"},
            ),
            0.31,
        ),
    ]
    db_client = SimpleNamespace(
        adapter=store,
        write_adapter=store,
        collection_name_for=lambda base: base,
        snapshot=lambda: (store, SimpleNamespace(collection_generation=None)),
    )
    repo = A2AAgentRepository(db_client)
    store._stores[repo.collection] = fake_lc_store

    off_results = repo.search_with_rerank("calculator", k=2)
    assert [r["relevance_score"] for r in off_results] == [0.84, 0.31]

    store.rerank_config = {"enabled": True, "region": "us-east-1"}
    store.rerank_service._bedrock_client = MagicMock()
    with patch("registry_pkgs.vector.core.reranker.create_reranker", side_effect=RuntimeError("throttled")):
        fallback_results = repo.search_with_rerank("calculator", k=2)
    assert [r["relevance_score"] for r in fallback_results] == [0.84, 0.31]


def test_delete_never_creates_missing_collection() -> None:
    """Deleting IDs from a missing collection returns True without creating it."""
    store, client, _ = _make_store()
    client.collections.exists.return_value = False

    assert store.delete([str(UUID(int=1))], collection_name="MissingCol") is True
    client.collections.create.assert_not_called()


def test_cached_store_skips_collection_exists_on_hot_path_search() -> None:
    """Once a collection's VectorStore is cached, steady-state searches skip collection_exists HTTP calls."""
    store, client, _ = _make_store()
    doc_id = str(UUID(int=5))
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search_with_relevance_scores.return_value = [
        (Document(page_content="hit", metadata={"uuid": doc_id}), 0.9)
    ]
    fake_lc_store.similarity_search.return_value = [Document(page_content="hit", metadata={})]
    store._stores["HotCol"] = fake_lc_store
    client.collections.exists.reset_mock()

    assert len(store.hybrid_search("q", collection_name="HotCol")) == 1
    assert len(store.near_vector("q", collection_name="HotCol")) == 1
    assert len(store.similarity_search("q", collection_name="HotCol")) == 1
    client.collections.exists.assert_not_called()


def test_close_clears_admin_schema_cache_and_rerank_client() -> None:
    """Closing the store clears cached per-collection vectorizer flags and Bedrock client."""
    store, client, _ = _make_store()
    store._weaviate_admin._needs_vector_on_patch["LegacyCol"] = True
    store.rerank_service._bedrock_client = MagicMock()

    store.close()

    assert store._weaviate_admin._needs_vector_on_patch == {}
    assert store.rerank_service._bedrock_client is None
    client.close.assert_called_once()


def test_similarity_search_populates_document_id_and_hybrid_fallback_forwards_kwargs() -> None:
    """similarity_search requests UUIDs and promotes Document.id; hybrid fallback preserves kwargs."""
    store, _, _ = _make_store()
    doc_id = str(UUID(int=77))
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search.return_value = [
        Document(page_content="hit", metadata={"uuid": doc_id, "server_id": "s1"})
    ]
    store._stores["TestCol"] = fake_lc_store

    sim_docs = store.similarity_search("q", k=3, collection_name="TestCol", tenant="t1")
    assert len(sim_docs) == 1
    assert sim_docs[0].id == doc_id
    assert "uuid" not in sim_docs[0].metadata
    assert fake_lc_store.similarity_search.call_args.kwargs["return_uuids"] is True
    assert fake_lc_store.similarity_search.call_args.kwargs["tenant"] == "t1"

    # Hybrid search pins return_uuids=True over caller kwargs and forwards tenant on fallback.
    calls: list[dict] = []

    def hybrid_then_vector(query, *, k, **kwargs):
        calls.append(dict(kwargs))
        if kwargs.get("alpha", 0.5) < 1.0:
            raise RuntimeError("hybrid failed")
        return [(Document(page_content="fb", metadata={"uuid": doc_id}), 0.8)]

    fake_lc_store.similarity_search_with_relevance_scores.side_effect = hybrid_then_vector
    fallback_docs = store.hybrid_search("q", k=2, alpha=0.5, collection_name="TestCol", tenant="t1", return_uuids=False)
    assert len(fallback_docs) == 1
    assert fallback_docs[0].id == doc_id
    assert calls[0]["alpha"] == 0.5
    assert calls[0]["return_uuids"] is True
    assert calls[0]["tenant"] == "t1"
    assert calls[1]["alpha"] == 1.0
    assert calls[1]["return_uuids"] is True
    assert calls[1]["tenant"] == "t1"


def test_describe_redacts_all_sensitive_config_keys() -> None:
    """describe() strips api_key, token, secret, password, and credential fields."""
    store = WeaviateStore(
        embedding=MagicMock(),
        config={
            "host": "weaviate.internal",
            "port": 8080,
            "api_key": "k1",
            "password": "p1",
            "auth_token": "t1",
            "client_secret": "s1",
            "aws_access_key_id": "ak1",
            "credential_path": "c1",
        },
    )
    described = store.describe()
    assert described["config"] == {"host": "weaviate.internal", "port": 8080}


def test_has_property_uses_single_schema_request_and_cached_get_collection_skips_exists() -> None:
    """has_property skips redundant exists checks; get_collection skips exists when cached in _stores."""
    store, client, collection = _make_store()
    collection.config.get.return_value = SimpleNamespace(properties=[SimpleNamespace(name="server_id")])
    client.collections.exists.reset_mock()

    assert store.has_property("HotCol", "server_id") is True
    client.collections.exists.assert_not_called()
    collection.config.get.assert_called_once()

    not_found = RuntimeError("not found")
    not_found.status_code = 404  # type: ignore[attr-defined]
    collection.config.get.side_effect = not_found
    assert store.has_property("MissingCol", "server_id") is False
    client.collections.exists.assert_not_called()

    store._stores["HotCol"] = MagicMock()
    assert store.get_collection("HotCol") is collection
    client.collections.exists.assert_not_called()

    client.collections.exists.return_value = False
    with pytest.raises(RuntimeError, match="Failed to get collection: ColdMissing"):
        store.get_collection("ColdMissing")


def test_scored_search_falls_back_when_store_lacks_relevance_score_fn() -> None:
    """Minimal LangChain stores raising NotImplementedError on relevance scores fall back to raw scores."""
    store, _, _ = _make_store()
    doc_id = str(UUID(int=88))
    fake_lc_store = MagicMock()
    fake_lc_store.similarity_search_with_relevance_scores.side_effect = NotImplementedError
    fake_lc_store.similarity_search_with_score.return_value = [
        (Document(id=doc_id, page_content="fallback", metadata={}), 0.66)
    ]
    store._stores["TestCol"] = fake_lc_store

    docs = store.near_vector("q", k=2, collection_name="TestCol")
    assert len(docs) == 1
    assert docs[0].id == doc_id
    assert docs[0].metadata["_score"] == 0.66


def test_admin_transport_errors_propagate_instead_of_returning_false_or_zero() -> None:
    """collection_exists, delete_by_filter, get_by_ids, and list_collections propagate transport errors."""
    store, client, collection = _make_store()
    client.collections.exists.side_effect = ConnectionError("weaviate down")
    with pytest.raises(ConnectionError, match="weaviate down"):
        store.collection_exists("TestCol")
    # Adapter delete must report False (not True) when existence check fails during an outage.
    assert store.delete([str(UUID(int=1))], collection_name="TestCol") is False

    client.collections.exists.side_effect = None
    client.collections.exists.return_value = True
    client.collections.list_all.side_effect = TimeoutError("list timeout")
    with pytest.raises(TimeoutError, match="list timeout"):
        store.list_collections()

    collection.data.delete_many.side_effect = TimeoutError("delete timeout")
    with pytest.raises(TimeoutError, match="delete timeout"):
        store.delete_by_filter({"server_id": "s1"}, collection_name="TestCol")

    collection.query.fetch_objects_by_ids.side_effect = TimeoutError("fetch timeout")
    with pytest.raises(TimeoutError, match="fetch timeout"):
        store.get_by_ids([str(UUID(int=1))], collection_name="TestCol")


def test_typed_weaviate_and_rerank_configs_work_directly() -> None:
    """WeaviateStore accepts typed WeaviateConfig and RerankConfig without manual dict unpacking."""
    from registry_pkgs.vector.config.config import RerankConfig
    from registry_pkgs.vector.enum.enums import VectorStoreType

    wcfg = WeaviateConfig(
        type=VectorStoreType.WEAVIATE,
        host="typed.weaviate.local",
        port=8090,
        grpc_port=50055,
        init_timeout=50,
        query_timeout=120,
        insert_timeout=90,
    )
    rcfg = RerankConfig(enabled=False, region="eu-west-1", model_id="cohere.rerank-v3-5:0")
    store = WeaviateStore(embedding=MagicMock(), config=wcfg, rerank_config=rcfg)

    assert store._client_manager.settings == wcfg
    assert store.rerank_enabled is False
    assert store.rerank_config["region"] == "eu-west-1"


@pytest.mark.asyncio
async def test_base_sync_repository_handles_adapter_without_admin_gracefully() -> None:
    """Adapters without an admin report supports_admin=False and skip metadata updates cleanly."""
    from langchain_core.vectorstores import InMemoryVectorStore

    from registry_pkgs.vector.adapters.adapter import VectorStoreAdapter

    embedding = MagicMock()
    adapter = VectorStoreAdapter(
        embedding=embedding,
        config={"backend": "minimal"},
        store_factory=lambda _name: InMemoryVectorStore(embedding=embedding),
    )
    assert adapter.supports_admin is False

    db_client = SimpleNamespace(adapter=adapter, write_adapter=adapter, collection_name_for=lambda base: base)
    repo = A2AAgentRepository(db_client)
    res = await repo.update_entity_metadata("agent_id", "a1", {"enabled": False})
    assert res.failed == 1
    assert res.error == "Adapter does not support metadata updates"

    with pytest.raises(RuntimeError, match="does not support drop_collection"):
        await repo.reset_collection()


def test_ensure_collection_public_api_and_create_error_preservation() -> None:
    """Adapter.ensure_collection delegates to admin; create errors are never masked by a failing exists() check."""
    store, client, _ = _make_store()
    client.collections.exists.return_value = False
    store.ensure_collection("NewCol")
    client.collections.create.assert_called_once()

    client.collections.create.reset_mock()
    client.collections.create.side_effect = RuntimeError("primary create boom")
    client.collections.exists.side_effect = [False, ConnectionError("secondary exists boom")]
    with pytest.raises(RuntimeError, match="primary create boom"):
        store.ensure_collection("BrokenCol")


def test_delete_by_filter_raises_on_partial_failures() -> None:
    """delete_by_filter raises RuntimeError when Weaviate reports any failed object deletions."""
    store, _, collection = _make_store()
    collection.data.delete_many.return_value = SimpleNamespace(successful=2, failed=1)
    with pytest.raises(RuntimeError, match="delete_many failed for 1 object"):
        store.delete_by_filter({"server_id": "s1"}, collection_name="TestCol")


def test_bm25_search_handles_transport_error_in_collection_lookup() -> None:
    """bm25_search logs and returns [] consistently even when collection_exists fails with a transport error."""
    store, client, _ = _make_store()
    client.collections.exists.side_effect = ConnectionError("weaviate unreachable")
    assert store.bm25_search("hello", collection_name="TestCol") == []


def test_client_manager_accepts_none_values_for_defaulted_fields_and_is_ready_delegates() -> None:
    """Explicit None entries in raw dict config fall back to WeaviateConfig defaults; is_ready delegates."""
    store = WeaviateStore(
        embedding=MagicMock(),
        config={"host": "weaviate.internal", "port": 8080, "grpc_port": None, "query_timeout": None},
    )
    assert store._client_manager.settings.grpc_port == 50051
    assert store._client_manager.settings.query_timeout == 300

    fake_client = MagicMock()
    fake_client.is_ready.return_value = True
    store._client = fake_client
    assert store.is_ready() is True
    fake_client.is_ready.assert_called_once()


def test_metadata_patch_serializes_datetime_values_consistently_with_insert() -> None:
    """update_metadata and batch_update_properties serialize datetime fields to ISO strings."""
    import datetime

    import weaviate.classes.config as wvc

    store, _, collection = _make_store()
    collection.config.get.return_value = SimpleNamespace(
        vectorizer=wvc.Vectorizers.NONE, vectorizer_config=None, vector_config=None
    )
    ts = datetime.datetime(2026, 12, 26, 10, 0, 0, tzinfo=datetime.UTC)
    doc_id = str(UUID(int=3))

    assert store.update_metadata(doc_id, {"updated_at": ts, "history": [ts], "content": "ignored"}, "TestCol") is True
    collection.data.update.assert_called_once_with(
        uuid=doc_id,
        properties={"updated_at": ts.isoformat(), "history": [ts.isoformat()]},
    )

    collection.data.update.reset_mock()
    assert store.batch_update_properties([doc_id], {"updated_at": ts}, "TestCol") == 1
    collection.data.update.assert_called_once_with(
        uuid=doc_id,
        properties={"updated_at": ts.isoformat()},
    )

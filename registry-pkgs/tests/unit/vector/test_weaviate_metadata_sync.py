from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import weaviate.classes.config as wvc
from langchain_core.documents import Document

from registry_pkgs.vector.backends.weaviate.admin import _config_has_server_vectorizer
from registry_pkgs.vector.backends.weaviate_store import WeaviateStore
from registry_pkgs.vector.repositories.a2a_agent_repository import A2AAgentRepository
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository
from registry_pkgs.vector.sync_result import VectorSyncResult


@pytest.fixture(params=["mcp", "a2a", "tools"])
def sync_kind(request: pytest.FixtureRequest) -> str:
    return request.param


def _make_repository(
    kind: str, successful_updates: int
) -> tuple[MCPServerRepository | A2AAgentRepository, SimpleNamespace, MagicMock]:
    repo_class = A2AAgentRepository if kind == "a2a" else MCPServerRepository
    entity_id = "entity-1"
    docs = [
        Document(
            id=str(UUID(int=index + 1)),
            page_content=f"Tool chunk {index}",
            metadata={
                repo_class.ENTITY_ID_PROPERTY: entity_id,
                "tool_name": "read_file" if index == 0 else "write_file",
            },
        )
        for index in range(3)
    ]
    collection = MagicMock()
    collection.config.get.return_value = SimpleNamespace(
        vectorizer=wvc.Vectorizers.NONE, vectorizer_config=None, vector_config=None
    )
    collection.query.fetch_objects.return_value = SimpleNamespace(
        objects=[
            SimpleNamespace(uuid=UUID(doc.id), properties={"content": doc.page_content, **doc.metadata}) for doc in docs
        ]
    )
    successful_ids = {doc.id for doc in docs[:successful_updates]}

    def update(*, uuid: str, properties: dict) -> None:
        if uuid not in successful_ids:
            raise RuntimeError("Weaviate write unavailable")

    collection.data.update.side_effect = update
    store = WeaviateStore(embedding=MagicMock(), config={})
    store.get_collection = MagicMock(return_value=collection)
    store.collection_exists = MagicMock(return_value=True)
    store.ensure_filterable_properties = MagicMock()
    repo = repo_class(
        SimpleNamespace(adapter=store, write_adapter=store, collection_name_for=lambda collection: collection)
    )
    repo.sync_to_vector_db = AsyncMock()
    entity = SimpleNamespace(
        id=entity_id,
        vectorContentHash="same-content",
        to_documents=lambda: docs,
        is_tool_disabled=lambda name: name == "read_file",
    )
    return repo, entity, collection


def _assert_patch_calls(collection: MagicMock) -> None:
    """Every patch is a bare property PATCH: no vector fetch, no vector kwarg, no batch context."""
    collection.query.fetch_objects_by_ids.assert_not_called()
    collection.query.fetch_object_by_id.assert_not_called()
    collection.batch.dynamic.assert_not_called()
    assert collection.data.update.call_args_list
    for call in collection.data.update.call_args_list:
        assert set(call.kwargs) == {"uuid", "properties"}


def _store_with_collection(*, server_vectorizer: bool = False) -> tuple[WeaviateStore, MagicMock]:
    collection = MagicMock()
    collection.config.get.return_value = SimpleNamespace(
        vectorizer=wvc.Vectorizers.TEXT2VEC_AWS if server_vectorizer else wvc.Vectorizers.NONE,
        vectorizer_config=None,
        vector_config=None,
    )
    store = WeaviateStore(embedding=MagicMock(), config={})
    store.get_collection = MagicMock(return_value=collection)
    return store, collection


@pytest.mark.asyncio
@pytest.mark.parametrize("successful_updates", [0, 1, 3], ids=["all-failed", "partly-failed", "all-succeeded"])
async def test_new_metadata_sync_reports_real_backend_short_writes(sync_kind: str, successful_updates: int) -> None:
    """Weaviate catches write errors and returns a count; the new entry points must inspect it."""
    repo, entity, collection = _make_repository(sync_kind, successful_updates)

    if sync_kind == "tools":
        result = await repo.sync_tools_enabled(entity, ["read_file", "write_file"])
    else:
        result = await repo.sync_entity_metadata(entity, {"enabled": False})

    expected = VectorSyncResult(metadata_updated=successful_updates)
    expected_dict = expected.to_dict() if sync_kind == "a2a" else expected.to_dict_mcp()
    if successful_updates < 3:
        assert result["error"]
        expected_dict["error"] = result["error"]
    assert result == expected_dict
    assert collection.query.fetch_objects.call_count == 1
    assert collection.data.update.call_count == 3
    _assert_patch_calls(collection)
    repo.sync_to_vector_db.assert_not_awaited()
    repo.adapter.embedding.embed_documents.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("successful_updates", [0, 1, 3], ids=["all-failed", "partly-failed", "all-succeeded"])
async def test_plain_metadata_patch_preserves_real_backend_count_contract(
    sync_kind: str, successful_updates: int
) -> None:
    """Script-facing patches retain their previous count-only result when the backend swallows errors."""
    repo, entity, collection = _make_repository(sync_kind, successful_updates)

    if sync_kind == "tools":
        result = await repo.update_tools_metadata(entity.id, ["read_file", "write_file"], {"tool_enabled": False})
    else:
        result = await repo.update_entity_metadata(repo.ENTITY_ID_PROPERTY, entity.id, {"enabled": False})

    assert result == VectorSyncResult(metadata_updated=successful_updates)
    assert collection.query.fetch_objects.call_count == 1
    assert collection.data.update.call_count == 3
    _assert_patch_calls(collection)
    repo.sync_to_vector_db.assert_not_awaited()
    repo.adapter.embedding.embed_documents.assert_not_called()


@pytest.mark.asyncio
async def test_metadata_sync_patch_call_shape(sync_kind: str) -> None:
    """Patches are bare property PATCHes on the matched doc UUIDs — no vector round-trip."""
    repo, entity, collection = _make_repository(sync_kind, successful_updates=3)
    doc_ids = {doc.id for doc in entity.to_documents()}

    if sync_kind == "tools":
        await repo.sync_tools_enabled(entity, ["read_file", "write_file"])
    else:
        await repo.sync_entity_metadata(entity, {"enabled": False})

    patched_ids = {call.kwargs["uuid"] for call in collection.data.update.call_args_list}
    assert patched_ids == doc_ids
    _assert_patch_calls(collection)


def test_batch_update_counts_failures_per_id_without_losing_others() -> None:
    """A failing per-id PATCH is counted as failed; other ids are still written."""
    store, collection = _store_with_collection()
    ids = [str(UUID(int=i)) for i in range(1, 4)]
    failing_id = ids[1]

    def update(*, uuid: str, properties: dict) -> None:
        if uuid == failing_id:
            raise RuntimeError("Weaviate write unavailable")

    collection.data.update.side_effect = update

    updated = store.batch_update_properties(ids, {"enabled": False}, "MCP_Servers")

    assert updated == 2
    assert collection.data.update.call_count == 3
    assert {call.kwargs["uuid"] for call in collection.data.update.call_args_list} == set(ids)
    for call in collection.data.update.call_args_list:
        assert set(call.kwargs) == {"uuid", "properties"}


def test_batch_update_excludes_content_and_empty_update_data_is_noop() -> None:
    """Reserved/vectorized fields are never patched through property updates, and empty data returns 0."""
    store, collection = _store_with_collection()
    ids = [str(UUID(int=1))]

    assert store.batch_update_properties(ids, {"content": "rewritten"}, "MCP_Servers") == 0
    assert store.batch_update_properties(ids, {"collection": "MCP_Servers"}, "MCP_Servers") == 0
    assert store.batch_update_properties([], {"enabled": False}, "MCP_Servers") == 0
    collection.data.update.assert_not_called()


def test_update_metadata_patches_properties_without_vector() -> None:
    """The single-document path PATCHes properties only and drops reserved/content keys."""
    store, collection = _store_with_collection()
    doc_id = str(UUID(int=7))

    assert (
        store.update_metadata(
            doc_id, {"enabled": False, "collection": "MCP_Servers", "content": "ignored"}, "MCP_Servers"
        )
        is True
    )
    call = collection.data.update.call_args
    assert call.kwargs["uuid"] == doc_id
    assert call.kwargs["properties"] == {"enabled": False}
    assert set(call.kwargs) == {"uuid", "properties"}


def test_update_metadata_empty_or_content_only_is_noop_without_rpc() -> None:
    """Content-only or reserved-only single-doc patches return False without calling Weaviate."""
    store, collection = _store_with_collection()
    doc_id = str(UUID(int=8))

    assert store.update_metadata(doc_id, {"content": "rewritten"}, "MCP_Servers") is False
    assert store.update_metadata(doc_id, {"collection": "MCP_Servers"}, "MCP_Servers") is False
    assert store.update_metadata(doc_id, {}, "MCP_Servers") is False
    collection.query.fetch_object_by_id.assert_not_called()
    collection.data.update.assert_not_called()


def test_update_metadata_write_error_returns_false() -> None:
    """A failed PATCH returns False instead of raising."""
    store, collection = _store_with_collection()
    collection.data.update.side_effect = RuntimeError("Weaviate write unavailable")

    assert store.update_metadata(str(UUID(int=10)), {"enabled": False}, "MCP_Servers") is False


@pytest.mark.asyncio
async def test_legacy_missing_vector_makes_metadata_sync_incomplete(sync_kind: str) -> None:
    """On legacy server-vectorized collections, a missing vector surfaces as incomplete, never a rebuild."""
    repo, entity, collection = _make_repository(sync_kind, successful_updates=3)
    collection.config.get.return_value = SimpleNamespace(
        vectorizer=wvc.Vectorizers.TEXT2VEC_AWS, vectorizer_config=None, vector_config=None
    )
    docs = entity.to_documents()
    vectors_by_id = {doc.id: [float(i)] * 4 for i, doc in enumerate(docs)}
    missing_id = docs[1].id
    del vectors_by_id[missing_id]

    collection.query.fetch_objects_by_ids.side_effect = lambda ids, **_: SimpleNamespace(
        objects=[
            SimpleNamespace(uuid=UUID(doc_id), vector={"default": vectors_by_id[doc_id]})
            for doc_id in ids
            if doc_id in vectors_by_id
        ]
    )
    collection.data.update.side_effect = None

    if sync_kind == "tools":
        result = await repo.sync_tools_enabled(entity, ["read_file", "write_file"])
    else:
        result = await repo.sync_entity_metadata(entity, {"enabled": False})

    assert result["error"] == "Metadata-only update incomplete: 2/3 docs updated"
    assert collection.data.update.call_count == 2
    assert missing_id not in {call.kwargs["uuid"] for call in collection.data.update.call_args_list}
    for call in collection.data.update.call_args_list:
        assert call.kwargs["vector"] == vectors_by_id[call.kwargs["uuid"]]
    repo.sync_to_vector_db.assert_not_awaited()


@pytest.mark.parametrize(
    "second_object",
    [
        None,
        SimpleNamespace(uuid=UUID(int=2), vector={}),
        SimpleNamespace(uuid=UUID(int=2), vector=None),
    ],
    ids=["not-returned", "empty-vector", "none-vector"],
)
def test_legacy_batch_update_skips_object_without_vector(second_object: SimpleNamespace | None) -> None:
    """An object that isn't returned, or has no vector, is not written and counts as failed."""
    store, collection = _store_with_collection(server_vectorizer=True)
    ids = [str(UUID(int=1)), str(UUID(int=2))]
    objects = [SimpleNamespace(uuid=UUID(ids[0]), vector={"default": [1.0, 2.0]})]
    if second_object is not None:
        objects.append(second_object)
    collection.query.fetch_objects_by_ids.return_value = SimpleNamespace(objects=objects)

    updated = store.batch_update_properties(ids, {"enabled": False}, "Legacy_MCP_Servers")

    assert updated == 1
    collection.query.fetch_objects_by_ids.assert_called_once_with(
        ids, limit=2, include_vector=True, return_properties=[]
    )
    collection.data.update.assert_called_once_with(uuid=ids[0], properties={"enabled": False}, vector=[1.0, 2.0])


def test_legacy_batch_update_counts_failed_chunk_without_losing_others() -> None:
    """A chunk (>100 IDs) whose vector fetch raises counts as failed; subsequent chunks still write."""
    store, collection = _store_with_collection(server_vectorizer=True)
    ids = [str(UUID(int=i)) for i in range(1, 102)]  # 101 ids -> chunks of 100 and 1

    def fetch(chunk_ids, *, limit, include_vector, return_properties):
        assert limit == len(chunk_ids)
        assert include_vector is True
        if len(chunk_ids) == 100:
            raise RuntimeError("Weaviate fetch unavailable")
        return SimpleNamespace(
            objects=[SimpleNamespace(uuid=UUID(doc_id), vector={"default": [0.1]}) for doc_id in chunk_ids]
        )

    collection.query.fetch_objects_by_ids.side_effect = fetch

    updated = store.batch_update_properties(ids, {"enabled": False}, "Legacy_MCP_Servers")

    assert updated == 1
    collection.data.update.assert_called_once_with(uuid=ids[-1], properties={"enabled": False}, vector=[0.1])


def test_legacy_server_vectorized_update_metadata_echoes_vector_and_handles_missing_or_errors() -> None:
    """Single-doc update on a legacy collection echoes vector; returns False on missing/absent/fetch error."""
    store, collection = _store_with_collection(server_vectorizer=True)
    doc_id = str(UUID(int=7))
    collection.query.fetch_object_by_id.return_value = SimpleNamespace(
        uuid=UUID(doc_id), vector={"default": [9.0, 8.0]}
    )

    assert store.update_metadata(doc_id, {"enabled": False, "collection": "Legacy"}, "Legacy") is True
    collection.data.update.assert_called_once_with(uuid=doc_id, properties={"enabled": False}, vector=[9.0, 8.0])

    collection.data.update.reset_mock()
    collection.query.fetch_object_by_id.return_value = SimpleNamespace(uuid=UUID(doc_id), vector={})
    assert store.update_metadata(doc_id, {"enabled": False}, "Legacy") is False
    collection.data.update.assert_not_called()

    collection.query.fetch_object_by_id.return_value = None
    assert store.update_metadata(doc_id, {"enabled": False}, "Legacy") is False
    collection.data.update.assert_not_called()

    collection.query.fetch_object_by_id.side_effect = RuntimeError("Weaviate fetch unavailable")
    assert store.update_metadata(doc_id, {"enabled": False}, "Legacy") is False
    collection.data.update.assert_not_called()


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            SimpleNamespace(
                vector_config={"default": SimpleNamespace(vectorizer=SimpleNamespace(vectorizer=wvc.Vectorizers.NONE))},
                vectorizer=None,
                vectorizer_config=None,
            ),
            False,
        ),
        (
            SimpleNamespace(
                vector_config={
                    "default": SimpleNamespace(vectorizer=SimpleNamespace(vectorizer=wvc.Vectorizers.NONE)),
                    "title": SimpleNamespace(vectorizer=SimpleNamespace(vectorizer=wvc.Vectorizers.TEXT2VEC_AWS)),
                },
                vectorizer=None,
                vectorizer_config=None,
            ),
            True,
        ),
        (
            SimpleNamespace(
                vector_config=None,
                vectorizer=None,
                vectorizer_config=SimpleNamespace(vectorizer=wvc.Vectorizers.NONE),
            ),
            False,
        ),
        (
            SimpleNamespace(
                vector_config=None,
                vectorizer=None,
                vectorizer_config=SimpleNamespace(vectorizer=wvc.Vectorizers.TEXT2VEC_OPENAI),
            ),
            True,
        ),
        (
            SimpleNamespace(
                vector_config=None,
                vectorizer=None,
                vectorizer_config=SimpleNamespace(vectorizer=None),
            ),
            True,
        ),
    ],
    ids=[
        "named-all-none",
        "named-mixed-server-vectorizer",
        "legacy-vectorizer-config-none",
        "legacy-vectorizer-config-openai",
        "legacy-vectorizer-config-unknown-fails-safe",
    ],
)
def test_config_has_server_vectorizer_handles_named_and_legacy_shapes(config: SimpleNamespace, expected: bool) -> None:
    """Named vector_config and legacy vectorizer_config shapes are classified accurately (fail-safe)."""
    assert _config_has_server_vectorizer(config) is expected


def test_config_inspection_error_fails_safe_without_caching() -> None:
    """If config.get() raises transiently, patch echoes vector and retries inspection next time."""
    store, collection = _store_with_collection(server_vectorizer=False)
    doc_id = str(UUID(int=11))
    collection.config.get.side_effect = [
        RuntimeError("transient config outage"),
        SimpleNamespace(vectorizer=wvc.Vectorizers.NONE, vectorizer_config=None, vector_config=None),
    ]
    collection.query.fetch_object_by_id.return_value = SimpleNamespace(uuid=UUID(doc_id), vector={"default": [1.0]})

    assert store.update_metadata(doc_id, {"enabled": False}, "Col") is True
    assert collection.data.update.call_args.kwargs["vector"] == [1.0]

    collection.query.fetch_object_by_id.reset_mock()
    collection.data.update.reset_mock()
    assert store.update_metadata(doc_id, {"enabled": True}, "Col") is True
    collection.query.fetch_object_by_id.assert_not_called()
    assert set(collection.data.update.call_args.kwargs) == {"uuid", "properties"}

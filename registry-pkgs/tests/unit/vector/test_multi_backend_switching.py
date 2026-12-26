"""Backend portability tests verifying ``VectorStoreAdapter`` across vector stores."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from a2a.types import AgentCard, AgentSkill
from beanie import PydanticObjectId
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import InMemoryVectorStore, VectorStore

from registry_pkgs.models.a2a_agent import A2AAgent, AgentConfig
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.vector.adapters.adapter import VectorStoreAdapter
from registry_pkgs.vector.core.filters import Comparison, CompoundFilter, FilterNode
from registry_pkgs.vector.core.protocols import FilterTranslator, VectorCollectionAdmin
from registry_pkgs.vector.repositories.a2a_agent_repository import A2AAgentRepository
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository


class _HashEmbeddings(Embeddings):
    """Deterministic lightweight embeddings for real cosine similarity in unit tests."""

    def __init__(self) -> None:
        self.embed_documents_calls = 0
        self.embed_query_calls = 0

    @staticmethod
    def _vec(text: str) -> list[float]:
        lower = text.lower()
        return [
            1.0 if "file" in lower or "read" in lower else 0.1,
            1.0 if "weather" in lower or "forecast" in lower else 0.1,
            1.0 if "agent" in lower or "research" in lower else 0.1,
            1.0 if "prompt" in lower or "resource" in lower else 0.1,
        ]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_documents_calls += 1
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.embed_query_calls += 1
        return self._vec(text)


class InMemoryFilterTranslator:
    """Translate ``FilterNode`` AST into ``Callable[[Document], bool]`` for ``InMemoryVectorStore``."""

    def is_native(self, filters: Any) -> bool:
        return callable(filters)

    def translate(self, node: FilterNode) -> Callable[[Document], bool]:
        if isinstance(node, Comparison):
            field, op, expected = node.field, node.op, node.value
            if op == "eq":
                return lambda doc: doc.metadata.get(field) == expected
            if op == "ne":
                return lambda doc: doc.metadata.get(field) != expected
            if op == "gt":
                return lambda doc: (v := doc.metadata.get(field)) is not None and v > expected
            if op == "gte":
                return lambda doc: (v := doc.metadata.get(field)) is not None and v >= expected
            if op == "lt":
                return lambda doc: (v := doc.metadata.get(field)) is not None and v < expected
            if op == "lte":
                return lambda doc: (v := doc.metadata.get(field)) is not None and v <= expected
            if op == "in":
                return lambda doc: doc.metadata.get(field) in expected
            raise ValueError(f"Unsupported op: {op}")

        if isinstance(node, CompoundFilter):
            preds = [self.translate(child) for child in node.children]
            if node.op == "and":
                return lambda doc: all(p(doc) for p in preds)
            return lambda doc: any(p(doc) for p in preds)

        raise ValueError(f"Unsupported node: {node}")


class InMemoryCollectionAdmin:
    """Thin ``VectorCollectionAdmin`` backed by a dict of real LangChain ``InMemoryVectorStore`` instances."""

    def __init__(self, embedding: Embeddings) -> None:
        self._embedding = embedding
        self.collections: dict[str, InMemoryVectorStore] = {}

    def get_or_create_store(self, collection_name: str) -> InMemoryVectorStore:
        self.ensure_collection(collection_name)
        return self.collections[collection_name]

    def ensure_collection(self, collection_name: str) -> None:
        self.collections.setdefault(collection_name, InMemoryVectorStore(embedding=self._embedding))

    def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    def drop_collection(self, collection_name: str) -> None:
        self.collections.pop(collection_name, None)

    def list_collections(self) -> list[str]:
        return list(self.collections.keys())

    def has_property(self, collection_name: str, property_name: str) -> bool:
        return collection_name in self.collections

    def ensure_filterable_properties(self, collection_name: str, property_names: dict[str, str] | list[str]) -> None:
        self.ensure_collection(collection_name)

    def _all_docs(self, collection_name: str) -> list[Document]:
        store = self.collections.get(collection_name)
        if store is None:
            return []
        return [
            Document(id=record["id"], page_content=record["text"], metadata=dict(record["metadata"]))
            for record in store.store.values()
        ]

    def filter_by_metadata(
        self,
        collection_name: str,
        native_filters: Any,
        limit: int = 100,
        *,
        raise_on_error: bool = False,
        **kwargs: Any,
    ) -> list[Document]:
        docs = self._all_docs(collection_name)
        if native_filters is not None:
            docs = [d for d in docs if native_filters(d)]
        return docs[:limit]

    def delete_by_filter(self, collection_name: str, native_filters: Any) -> int:
        if native_filters is None:
            return 0
        matched = self.filter_by_metadata(collection_name, native_filters, limit=10_000)
        ids = [d.id for d in matched if d.id]
        if ids and collection_name in self.collections:
            self.collections[collection_name].delete(ids=ids)
        return len(ids)

    def get_by_ids(self, collection_name: str, ids: list[str]) -> list[Document]:
        store = self.collections.get(collection_name)
        return store.get_by_ids(ids) if store is not None else []

    def iter_property_values(self, collection_name: str, property_name: str) -> Iterator[str]:
        for doc in self._all_docs(collection_name):
            val = doc.metadata.get(property_name)
            if val is not None:
                yield str(val)

    def update_metadata(self, collection_name: str, doc_id: str, metadata: dict[str, Any]) -> bool:
        store = self.collections.get(collection_name)
        if store is None or doc_id not in store.store:
            return False
        store.store[doc_id]["metadata"].update(metadata)
        return True

    def batch_update_properties(self, collection_name: str, doc_ids: list[str], update_data: dict[str, Any]) -> int:
        return sum(1 for doc_id in doc_ids if self.update_metadata(collection_name, doc_id, update_data))

    def check_write_errors(self, collection_name: str) -> None:
        return None

    def is_ready(self) -> bool:
        return True

    def close(self) -> None:
        self.collections.clear()


@dataclass(frozen=True)
class QdrantFieldCondition:
    key: str
    op: str
    value: Any


@dataclass(frozen=True)
class QdrantFilter:
    must: tuple[Any, ...] = ()
    should: tuple[Any, ...] = ()


class QdrantFilterTranslator:
    """Translate ``FilterNode`` AST into Qdrant-style ``Filter(must=..., should=...)``."""

    def is_native(self, filters: Any) -> bool:
        return isinstance(filters, QdrantFilter)

    def translate(self, node: FilterNode) -> QdrantFilter:
        if isinstance(node, Comparison):
            return QdrantFilter(must=(QdrantFieldCondition(key=node.field, op=node.op, value=node.value),))
        if isinstance(node, CompoundFilter):
            children = tuple(self.translate(c) for c in node.children)
            if node.op == "and":
                return QdrantFilter(must=children)
            return QdrantFilter(should=children)
        raise ValueError(f"Unsupported filter node: {node}")


def _eval_qdrant_filter(f: QdrantFilter | QdrantFieldCondition | None, payload: dict[str, Any]) -> bool:
    if f is None:
        return True
    if isinstance(f, QdrantFieldCondition):
        actual = payload.get(f.key)
        if f.op == "eq":
            return actual == f.value
        if f.op == "ne":
            return actual != f.value
        if f.op == "in":
            return actual in f.value
        if f.op == "gt":
            return actual is not None and actual > f.value
        if f.op == "gte":
            return actual is not None and actual >= f.value
        if f.op == "lt":
            return actual is not None and actual < f.value
        if f.op == "lte":
            return actual is not None and actual <= f.value
        return False
    must_ok = all(_eval_qdrant_filter(c, payload) for c in f.must) if f.must else True
    should_ok = any(_eval_qdrant_filter(c, payload) for c in f.should) if f.should else True
    return must_ok and should_ok


class SimulatedQdrantVectorStore(VectorStore):
    """Minimal LangChain ``VectorStore`` mirroring ``langchain_qdrant.QdrantVectorStore``."""

    def __init__(self, embedding: Embeddings, points: dict[str, dict[str, Any]]) -> None:
        self._embedding = embedding
        self._points = points

    def add_texts(self, texts, metadatas=None, *, ids=None, **kwargs) -> list[str]:
        texts_list = list(texts)
        vectors = self._embedding.embed_documents(texts_list)
        out_ids: list[str] = []
        for i, text in enumerate(texts_list):
            pid = str(ids[i]) if ids else f"q-{len(self._points)}"
            self._points[pid] = {
                "id": pid,
                "text": text,
                "vector": vectors[i],
                "payload": dict(metadatas[i]) if metadatas else {},
            }
            out_ids.append(pid)
        return out_ids

    def delete(self, ids=None, **kwargs) -> bool:
        for pid in ids or []:
            self._points.pop(str(pid), None)
        return True

    def similarity_search(self, query: str, k: int = 4, **kwargs) -> list[Document]:
        return [doc for doc, _ in self.similarity_search_with_score(query, k=k, **kwargs)]

    def similarity_search_with_score(
        self, query: str, k: int = 4, filter: QdrantFilter | None = None, **kwargs
    ) -> list[tuple[Document, float]]:
        qvec = self._embedding.embed_query(query)
        scored: list[tuple[Document, float]] = []
        for pt in self._points.values():
            if not _eval_qdrant_filter(filter, pt["payload"]):
                continue
            dot = sum(a * b for a, b in zip(qvec, pt["vector"], strict=True))
            norm_q = sum(a * a for a in qvec) ** 0.5
            norm_v = sum(b * b for b in pt["vector"]) ** 0.5
            score = dot / (norm_q * norm_v) if norm_q and norm_v else 0.0
            scored.append((Document(id=pt["id"], page_content=pt["text"], metadata=dict(pt["payload"])), score))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:k]

    @classmethod
    def from_texts(cls, texts, embedding, metadatas=None, **kwargs):
        store = cls(embedding=embedding, points={})
        store.add_texts(texts, metadatas=metadatas, **kwargs)
        return store


class SimulatedQdrantAdmin:
    """In-memory Qdrant admin supporting payload-only metadata patches."""

    def __init__(self, embedding: Embeddings) -> None:
        self._embedding = embedding
        self.collections: dict[str, dict[str, dict[str, Any]]] = {}

    def build_store(self, collection_name: str) -> SimulatedQdrantVectorStore:
        self.ensure_collection(collection_name)
        return SimulatedQdrantVectorStore(self._embedding, self.collections[collection_name])

    def ensure_collection(self, collection_name: str) -> None:
        self.collections.setdefault(collection_name, {})

    def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    def drop_collection(self, collection_name: str) -> None:
        self.collections.pop(collection_name, None)

    def list_collections(self) -> list[str]:
        return list(self.collections.keys())

    def has_property(self, collection_name: str, property_name: str) -> bool:
        return collection_name in self.collections

    def ensure_filterable_properties(self, collection_name: str, property_names: dict[str, str] | list[str]) -> None:
        self.ensure_collection(collection_name)

    def filter_by_metadata(
        self, collection_name: str, native_filters: Any, limit: int = 100, *, raise_on_error: bool = False, **kwargs
    ) -> list[Document]:
        points = self.collections.get(collection_name, {})
        docs = [
            Document(id=pt["id"], page_content=pt["text"], metadata=dict(pt["payload"]))
            for pt in points.values()
            if _eval_qdrant_filter(native_filters, pt["payload"])
        ]
        return docs[:limit]

    def delete_by_filter(self, collection_name: str, native_filters: Any) -> int:
        if native_filters is None:
            return 0
        points = self.collections.get(collection_name, {})
        to_delete = [pid for pid, pt in points.items() if _eval_qdrant_filter(native_filters, pt["payload"])]
        for pid in to_delete:
            del points[pid]
        return len(to_delete)

    def get_by_ids(self, collection_name: str, ids: list[str]) -> list[Document]:
        points = self.collections.get(collection_name, {})
        return [
            Document(id=points[pid]["id"], page_content=points[pid]["text"], metadata=dict(points[pid]["payload"]))
            for pid in ids
            if pid in points
        ]

    def iter_property_values(self, collection_name: str, property_name: str) -> Iterator[str]:
        for pt in self.collections.get(collection_name, {}).values():
            val = pt["payload"].get(property_name)
            if val is not None:
                yield str(val)

    def update_metadata(self, collection_name: str, doc_id: str, metadata: dict[str, Any]) -> bool:
        points = self.collections.get(collection_name, {})
        if doc_id not in points:
            return False
        points[doc_id]["payload"].update(metadata)
        return True

    def batch_update_properties(self, collection_name: str, doc_ids: list[str], update_data: dict[str, Any]) -> int:
        return sum(1 for doc_id in doc_ids if self.update_metadata(collection_name, doc_id, update_data))

    def check_write_errors(self, collection_name: str) -> None:
        return None

    def is_ready(self) -> bool:
        return True

    def close(self) -> None:
        self.collections.clear()


def _make_server() -> ExtendedMCPServer:
    tool = {"type": "function", "function": {"name": "t", "description": "d", "parameters": {}}}
    return ExtendedMCPServer.model_construct(
        id=PydanticObjectId(),
        serverName="filesystem-server",
        config={
            "title": "Filesystem Server",
            "description": "Read and write local files",
            "type": "streamable-http",
            "url": "https://example.com/mcp",
            "enabled": True,
            "toolFunctions": {
                "read_file": {**tool, "mcpToolName": "read_file"},
                "weather_forecast": {**tool, "mcpToolName": "weather_forecast"},
            },
            "resources": [],
            "prompts": [],
        },
        author=PydanticObjectId(),
        path="/mcp/filesystem",
        registryDisabledTools=[],
    )


def _make_agent() -> A2AAgent:
    return A2AAgent.model_construct(
        id=PydanticObjectId(),
        path="research-agent",
        card=AgentCard(
            name="Research Agent",
            description="Deep research assistant",
            url="https://example.com/a2a",
            version="1.0.0",
            capabilities={"streaming": True},
            defaultInputModes=["text/plain"],
            defaultOutputModes=["application/json"],
            skills=[AgentSkill(id="s1", name="Research", description="Run literature research", tags=["research"])],
        ),
        config=AgentConfig(title="Research Agent", description="Deep research assistant", type="jsonrpc", enabled=True),
        tags=[],
        author=PydanticObjectId(),
    )


def _make_adapter(backend: str) -> tuple[VectorStoreAdapter, _HashEmbeddings]:
    embedding = _HashEmbeddings()
    rerank_cfg = {"enabled": True, "region": "us-east-1", "model_id": "cohere.rerank-v3-5:0"}

    if backend == "in_memory":
        admin = InMemoryCollectionAdmin(embedding)
        translator = InMemoryFilterTranslator()
        assert isinstance(admin, VectorCollectionAdmin)
        assert isinstance(translator, FilterTranslator)
        adapter = VectorStoreAdapter(
            embedding=embedding,
            config={"backend": "in_memory"},
            rerank_config=rerank_cfg,
            store_factory=admin.get_or_create_store,
            admin=admin,
            filter_translator=translator,
            filter_kwarg="filter",
        )
        return adapter, embedding

    if backend == "qdrant_sim":
        admin = SimulatedQdrantAdmin(embedding)
        translator = QdrantFilterTranslator()
        assert isinstance(admin, VectorCollectionAdmin)
        assert isinstance(translator, FilterTranslator)
        adapter = VectorStoreAdapter(
            embedding=embedding,
            config={"backend": "qdrant"},
            rerank_config=rerank_cfg,
            store_factory=admin.build_store,
            admin=admin,
            filter_translator=translator,
            filter_kwarg="filter",
        )
        return adapter, embedding

    raise ValueError(f"Unknown backend: {backend}")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["in_memory", "qdrant_sim"])
async def test_full_mcp_and_a2a_lifecycle_works_identically_across_vector_dbs(backend: str) -> None:
    """Repositories and reranking work identically across pluggable LangChain backends."""
    adapter, embedding = _make_adapter(backend)
    db_client = SimpleNamespace(
        adapter=adapter,
        write_adapter=adapter,
        collection_name_for=lambda base: base,
        snapshot=lambda: (adapter, SimpleNamespace(collection_generation=None)),
    )
    mcp_repo = MCPServerRepository(db_client)
    a2a_repo = A2AAgentRepository(db_client)

    server = _make_server()
    agent = _make_agent()

    mcp_sync = await mcp_repo.sync_to_vector_db(server)
    assert mcp_sync["error"] is None
    assert mcp_sync["indexed_tools"] == 2

    a2a_sync = await a2a_repo.sync_to_vector_db(agent)
    assert a2a_sync["error"] is None
    assert a2a_sync["indexed"] >= 1

    hits = await mcp_repo.asearch(
        "read local file",
        k=5,
        filters={"enabled": True, "$or": [{"tool_name": "read_file"}, {"tool_name": "weather_forecast"}]},
    )
    assert len(hits) == 2
    assert hits[0]["tool_name"] == "read_file"

    with pytest.raises(ValueError):
        adapter.normalize_filters({"tool_name": []})

    adapter.rerank_service._bedrock_client = MagicMock(name="cached_bedrock")
    fake_reranker = MagicMock()
    fake_reranker.compress_documents.side_effect = lambda documents, query: list(reversed(documents))[:1]
    with patch("registry_pkgs.vector.core.reranker.create_reranker", return_value=fake_reranker) as mock_create:
        reranked = await mcp_repo.asearch_with_rerank("weather forecast", k=1)
    assert len(reranked) == 1
    mock_create.assert_called_once()

    retriever = adapter.as_retriever(mcp_repo.collection, search_kwargs={"k": 1})
    retrieved_docs = retriever.invoke("read local file")
    assert len(retrieved_docs) == 1

    # Metadata-only patch must not call embed_documents.
    embeds_before = embedding.embed_documents_calls
    patch_res = await mcp_repo.sync_entity_metadata(server, {"enabled": False})
    assert patch_res["error"] is None
    assert patch_res["metadata_updated"] == 2
    assert embedding.embed_documents_calls == embeds_before

    assert await mcp_repo.asearch("read local file", k=5, filters={"enabled": True}) == []

    assert await mcp_repo.alist_entity_ids() == {str(server.id)}
    assert await a2a_repo.alist_entity_ids() == {str(agent.id)}

    assert await mcp_repo.delete_by_server_id(str(server.id)) == 2
    assert await mcp_repo.alist_entity_ids() == set()

    assert a2a_repo.delete(str(agent.id), is_server_id=True) is True
    assert await a2a_repo.alist_entity_ids() == set()

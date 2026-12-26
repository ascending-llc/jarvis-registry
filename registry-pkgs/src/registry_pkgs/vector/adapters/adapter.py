"""LangChain-backed vector store gateway."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from typing import Any

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore, VectorStoreRetriever

from ..config.config import RerankConfig
from ..core.filters import normalize_filter
from ..core.protocols import FilterTranslator, KeywordSearchable, NearTextSearchable, VectorCollectionAdmin
from ..core.reranker import RerankService
from ..enum.enums import SearchType

logger = logging.getLogger(__name__)

_SENSITIVE_CONFIG_TOKENS = ("key", "secret", "password", "token", "credential")


def _normalize_doc(doc: Document, score: float | None = None) -> Document:
    """Promote `metadata["uuid"]` to `Document.id` and optionally attach `_score`."""
    metadata = dict(doc.metadata) if doc.metadata else {}
    uuid_val = metadata.pop("uuid", None)
    doc_id = doc.id or (str(uuid_val) if uuid_val is not None else None)
    if score is not None:
        metadata.setdefault("_score", score)
    return Document(page_content=doc.page_content, metadata=metadata, id=doc_id)


def _finalize_scored_docs(docs_and_scores: list[tuple[Document, float]]) -> list[Document]:
    """Convert `(Document, score)` pairs into normalized `Document` objects."""
    return [_normalize_doc(doc, score) for doc, score in docs_and_scores]


class VectorStoreAdapter:
    """Vector store gateway composing a LangChain store, admin, filter translator, and reranker.

    Provides a backend-agnostic interface over any LangChain `VectorStore`
    implementation while delegating schema management, metadata patching, and
    native filter translation to pluggable helpers.
    """

    def __init__(
        self,
        embedding: Embeddings | None,
        config: dict[str, Any],
        embedding_config: dict[str, Any] | None = None,
        rerank_config: RerankConfig | dict[str, Any] | None = None,
        *,
        store_factory: Callable[[str], VectorStore] | None = None,
        admin: VectorCollectionAdmin | None = None,
        filter_translator: FilterTranslator | None = None,
        rerank_service: RerankService | None = None,
        filter_kwarg: str = "filter",
    ):
        """Initialize the vector store adapter.

        Args:
            embedding: LangChain `Embeddings` instance for client-side vectorization,
                or `None` for metadata-only usage.
            config: Backend connection and collection configuration dictionary.
            embedding_config: Optional metadata describing the active embedding model.
            rerank_config: Optional typed `RerankConfig` or dict for `RerankService`.
            store_factory: Factory callable taking a collection name and returning a
                LangChain `VectorStore`.
            admin: Optional `VectorCollectionAdmin` handling schema, batch patches,
                and lifecycle operations.
            filter_translator: Optional `FilterTranslator` converting dict filters
                into native backend filters.
            rerank_service: Optional preconfigured `RerankService` instance.
            filter_kwarg: Keyword argument name used to pass native filters to the
                underlying LangChain `VectorStore` search methods.
        """
        self.embedding = embedding
        self.config = config
        self.embedding_config = embedding_config or {}

        self._default_collection = config.get("collection_name", "Default")
        self._stores: dict[str, VectorStore] = {}
        self._stores_lock = threading.Lock()

        self._store_factory = store_factory
        self._admin = admin
        self._filter_translator = filter_translator
        self._rerank_service = rerank_service or RerankService(rerank_config)
        self._filter_kwarg = filter_kwarg

    @property
    def supports_admin(self) -> bool:
        """Whether a `VectorCollectionAdmin` is wired for schema and metadata operations."""
        return self._admin is not None

    @property
    def rerank_service(self) -> RerankService:
        """Backend-agnostic reranking service composed into this adapter."""
        return self._rerank_service

    @property
    def rerank_config(self) -> dict[str, Any]:
        """Rerank configuration owned by `RerankService`."""
        return self._rerank_service.config

    @rerank_config.setter
    def rerank_config(self, value: RerankConfig | dict[str, Any] | None) -> None:
        self._rerank_service.update_config(value)

    @property
    def rerank_enabled(self) -> bool:
        """Whether reranking is enabled (defaults to True when unset)."""
        return self._rerank_service.enabled

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _resolve_collection(self, collection_name: str | None) -> str:
        name = collection_name or self._default_collection
        if not name:
            raise ValueError(
                "collection_name is required but was not provided. "
                "This usually means the adapter was not properly initialized with a collection name."
            )
        return name

    def _create_vector_store(self, collection_name: str) -> VectorStore:
        """Create a LangChain `VectorStore` for `collection_name`."""
        if self._store_factory is not None:
            return self._store_factory(collection_name)
        raise NotImplementedError(
            f"{self.__class__.__name__} must supply store_factory or override _create_vector_store()."
        )

    def _default_search_kwargs(self) -> dict[str, Any]:
        """Return backend kwargs appended to LangChain search calls."""
        return {}

    def get_vector_store(self, collection_name: str | None = None) -> VectorStore:
        """Return the cached LangChain `VectorStore` for `collection_name`.

        Args:
            collection_name: Target collection name; defaults to the adapter default.

        Returns:
            Cached or newly created LangChain `VectorStore` instance.
        """
        name = self._resolve_collection(collection_name)
        store = self._stores.get(name)
        if store is not None:
            return store
        with self._stores_lock:
            store = self._stores.get(name)
            if store is None:
                store = self._create_vector_store(name)
                self._stores[name] = store
            return store

    def as_retriever(self, collection_name: str | None = None, **kwargs: Any) -> VectorStoreRetriever:
        """Return a LangChain `VectorStoreRetriever` for `collection_name`.

        Args:
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Forwarded to `VectorStore.as_retriever` (e.g. `search_type`,
                `search_kwargs`).

        Returns:
            LangChain `VectorStoreRetriever` compatible with LCEL chains.

        Examples:
            >>> retriever = adapter.as_retriever("MCP_Servers", search_kwargs={"k": 5})
            >>> docs = retriever.invoke("weather tool")
        """
        return self.get_vector_store(collection_name).as_retriever(**kwargs)

    def close(self) -> None:
        """Close backend connections and clear cached stores."""
        with self._stores_lock:
            self._stores.clear()
        if self._admin is not None:
            self._admin.close()
        self._rerank_service.close()

    def normalize_filters(self, filters: Any) -> Any:
        """Translate a filter dict into a backend-native filter (fail-closed).

        Args:
            filters: `None`, an empty dict, a Mongo-style filter dict, or an
                already-native backend filter object.

        Returns:
            Backend-native filter object, or `None` when `filters` is empty.

        Raises:
            ValueError: If the filter type or an operator is unsupported.
            NotImplementedError: If a non-empty filter is supplied without a
                configured `FilterTranslator`.
        """
        if self._filter_translator is not None:
            return normalize_filter(filters, self._filter_translator)
        if filters is None or (isinstance(filters, dict) and not filters):
            return None
        if isinstance(filters, dict):
            raise NotImplementedError(f"{self.__class__.__name__} must supply filter_translator to normalize dicts.")
        raise ValueError(f"Unsupported filter type: {type(filters).__name__}")

    def add_documents(self, documents: list[Document], collection_name: str | None = None, **kwargs: Any) -> list[str]:
        """Insert documents via the LangChain `VectorStore` and verify write errors.

        Args:
            documents: LangChain `Document` objects to index.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Backend-specific write arguments (e.g. `ids`).

        Returns:
            List of written document IDs.
        """
        if not documents:
            return []
        name = self._resolve_collection(collection_name)
        store = self.get_vector_store(name)
        ids = store.add_documents(documents, **kwargs)
        if self._admin is not None:
            self._admin.check_write_errors(name)
        return ids

    def delete(self, ids: list[str], collection_name: str | None = None, **kwargs: Any) -> bool | None:
        """Delete documents by ID without creating missing collections.

        Args:
            ids: Document IDs to remove.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra backend-specific delete options.

        Returns:
            True if the delete succeeded (or collection did not exist), False on error.
        """
        if not ids:
            return True
        name = self._resolve_collection(collection_name)
        try:
            if name not in self._stores and self._admin is not None and not self._admin.collection_exists(name):
                return True
            store = self.get_vector_store(name)
            result = store.delete(ids, **kwargs)
            return True if result is None else bool(result)
        except Exception as e:
            logger.error("Failed to delete documents: %s", e)
            return False

    def similarity_search(
        self,
        query: str,
        k: int = 10,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run similarity search without creating missing collections.

        Args:
            query: Search query text.
            k: Maximum number of results to return.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra arguments forwarded to `VectorStore.similarity_search`.

        Returns:
            Normalized LangChain `Document` objects with `id` populated, or `[]`
            if the target collection does not exist.
        """
        name = self._resolve_collection(collection_name)
        native_filters = self.normalize_filters(filters)
        if name not in self._stores and self._admin is not None and not self._admin.collection_exists(name):
            return []
        store = self.get_vector_store(name)
        search_kwargs = (
            ({self._filter_kwarg: native_filters} if native_filters is not None else {})
            | kwargs
            | self._default_search_kwargs()
        )
        return [_normalize_doc(doc) for doc in store.similarity_search(query, k=k, **search_kwargs)]

    def _scored_search_native(
        self,
        query: str,
        k: int,
        native_filters: Any,
        collection_name: str | None,
        extra_kwargs: dict[str, Any],
    ) -> list[Document]:
        """Run scored search with normalized `[0.0, 1.0]` relevance scores.

        Uses LangChain's `similarity_search_with_relevance_scores` so backend
        `relevance_score_fn` normalizers run consistently across stores; falls
        back to `similarity_search_with_score` for minimal stores (such as
        `InMemoryVectorStore`) that do not implement `_select_relevance_score_fn`.
        """
        name = self._resolve_collection(collection_name)
        if name not in self._stores and self._admin is not None and not self._admin.collection_exists(name):
            return []
        store = self.get_vector_store(name)
        search_kwargs = (
            ({self._filter_kwarg: native_filters} if native_filters is not None else {})
            | extra_kwargs
            | self._default_search_kwargs()
        )
        try:
            docs_and_scores = store.similarity_search_with_relevance_scores(query, k=k, **search_kwargs)
        except NotImplementedError:
            docs_and_scores = store.similarity_search_with_score(query, k=k, **search_kwargs)
        return _finalize_scored_docs(docs_and_scores)

    def near_vector(
        self,
        query: str,
        k: int = 10,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run vector similarity search with client-side embeddings.

        Args:
            query: Search query text.
            k: Maximum number of results to return.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra arguments forwarded to the backend vector search.

        Returns:
            Matching `Document` objects with `metadata["_score"]`, or `[]` on error.
        """
        native_filters = self.normalize_filters(filters)
        try:
            return self._scored_search_native(
                query, k=k, native_filters=native_filters, collection_name=collection_name, extra_kwargs=kwargs
            )
        except Exception as e:
            logger.error("Near vector search failed: %s", e)
            return []

    def hybrid_search(
        self,
        query: str,
        k: int = 10,
        alpha: float = 0.5,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run hybrid search, falling back to `near_vector` on backend error.

        Args:
            query: Search query text.
            k: Maximum number of results to return.
            alpha: Hybrid weighting factor (`0.0` keyword to `1.0` vector).
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra backend search arguments.

        Returns:
            Matching `Document` objects with `metadata["_score"]`.
        """
        native_filters = self.normalize_filters(filters)
        try:
            return self._scored_search_native(
                query, k=k, native_filters=native_filters, collection_name=collection_name, extra_kwargs=kwargs
            )
        except Exception as e:
            logger.error("Hybrid search failed: %s; falling back to vector search", e)
            return self.near_vector(query=query, k=k, filters=native_filters, collection_name=collection_name, **kwargs)

    def bm25_search(
        self,
        query: str,
        k: int = 10,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run BM25 keyword search via `admin.bm25_search`, falling back to `near_vector`.

        Args:
            query: Keyword query text.
            k: Maximum number of results to return.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra backend search arguments.

        Returns:
            Matching `Document` objects.
        """
        name = self._resolve_collection(collection_name)
        native_filters = self.normalize_filters(filters)
        if isinstance(self._admin, KeywordSearchable):
            return self._admin.bm25_search(name, query=query, k=k, native_filters=native_filters, **kwargs)
        return self.near_vector(query=query, k=k, filters=native_filters, collection_name=name, **kwargs)

    def near_text(
        self,
        query: str,
        k: int = 10,
        alpha: float = 0.5,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run text semantic search via `NearTextSearchable`, falling back to `near_vector`.

        Args:
            query: Search query text.
            k: Maximum number of results to return.
            alpha: Unused in default fallback; kept for API symmetry with `hybrid_search`.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra backend search arguments.

        Returns:
            Matching `Document` objects.
        """
        name = self._resolve_collection(collection_name)
        native_filters = self.normalize_filters(filters)
        if isinstance(self._admin, NearTextSearchable):
            return self._admin.near_text_search(name, query=query, k=k, native_filters=native_filters, **kwargs)
        return self.near_vector(query=query, k=k, filters=native_filters, collection_name=name, **kwargs)

    def search(
        self,
        query: str,
        search_type: SearchType = SearchType.HYBRID,
        k: int = 10,
        filters: Any = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Dispatch search across configured `SearchType` strategies.

        Args:
            query: Search query text.
            search_type: Strategy enum (`HYBRID`, `BM25`, `NEAR_TEXT`, `NEAR_VECTOR`,
                or `SIMILARITY_STORE`).
            k: Maximum number of results to return.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra arguments forwarded to the chosen search method.

        Returns:
            Matching `Document` objects.

        Raises:
            ValueError: If `search_type` is not recognized.
        """
        if search_type == SearchType.BM25:
            return self.bm25_search(query=query, k=k, filters=filters, collection_name=collection_name, **kwargs)
        if search_type == SearchType.HYBRID:
            return self.hybrid_search(query=query, k=k, filters=filters, collection_name=collection_name, **kwargs)
        if search_type == SearchType.NEAR_TEXT:
            return self.near_text(query=query, k=k, filters=filters, collection_name=collection_name, **kwargs)
        if search_type in (SearchType.NEAR_VECTOR, SearchType.SIMILARITY_STORE):
            return self.near_vector(query=query, k=k, filters=filters, collection_name=collection_name, **kwargs)
        logger.error("Unknown search type: %s", search_type)
        raise ValueError(f"Unknown search type: {search_type}")

    def search_with_rerank(
        self,
        query: str,
        k: int = 10,
        candidate_k: int | None = None,
        search_type: SearchType = SearchType.HYBRID,
        filters: Any = None,
        reranker_type: str = "bedrock_cohere",
        reranker_kwargs: dict[str, Any] | None = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Retrieve candidates and rerank them via `RerankService`.

        When reranking is disabled, delegates directly to `search()` with `k`.

        Args:
            query: Search query text.
            k: Number of final reranked documents to return.
            candidate_k: Candidate pool size fetched before reranking; defaults to
                `min(k * 3, 100)`.
            search_type: Initial retrieval strategy.
            filters: Mongo-style filter dict, native backend filter, or `None`.
            reranker_type: Reranker implementation key passed to `create_reranker`.
            reranker_kwargs: Optional overrides merged into reranker config.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra arguments forwarded to the initial search call.

        Returns:
            Top `k` reranked `Document` objects (or top `k` candidates if reranking fails).
        """
        if not self.rerank_enabled:
            logger.debug("Reranking disabled; running plain search")
            return self.search(
                query=query,
                search_type=search_type,
                k=k,
                filters=filters,
                collection_name=collection_name,
                **kwargs,
            )

        normalized_filters = self.normalize_filters(filters)
        if candidate_k is None:
            candidate_k = min(k * 3, 100)

        logger.debug("Fetching %d candidates for reranking", candidate_k)
        candidates = self.search(
            query=query,
            search_type=search_type,
            k=candidate_k,
            filters=normalized_filters,
            collection_name=collection_name,
            **kwargs,
        )
        if not candidates:
            logger.warning("No candidates found for reranking")
            return []

        return self._rerank_service.rerank(
            query=query,
            candidates=candidates,
            k=k,
            reranker_type=reranker_type,
            reranker_kwargs=reranker_kwargs,
        )

    def _require_admin(self, op_name: str) -> VectorCollectionAdmin:
        if self._admin is None:
            raise NotImplementedError(f"{self.__class__.__name__} does not have an admin configured for {op_name}().")
        return self._admin

    def is_ready(self) -> bool:
        if self._admin is not None:
            return self._admin.is_ready()
        return True

    def ensure_collection(self, collection_name: str | None = None) -> None:
        """Create the collection if it does not already exist.

        Args:
            collection_name: Target collection name; defaults to the adapter default.
        """
        name = self._resolve_collection(collection_name)
        self._require_admin("ensure_collection").ensure_collection(name)

    def collection_exists(self, collection_name: str | None = None) -> bool:
        name = self._resolve_collection(collection_name)
        if self._admin is not None:
            return self._admin.collection_exists(name)
        return name in self._stores

    def list_collections(self) -> list[str]:
        if self._admin is not None:
            return self._admin.list_collections()
        with self._stores_lock:
            return list(self._stores.keys())

    def drop_collection(self, collection_name: str) -> None:
        self._require_admin("drop_collection").drop_collection(collection_name)
        with self._stores_lock:
            self._stores.pop(collection_name, None)

    def has_property(self, collection_name: str, property_name: str) -> bool:
        if self._admin is not None:
            return self._admin.has_property(collection_name, property_name)
        return True

    def ensure_filterable_properties(self, collection_name: str, property_names: dict[str, str] | list[str]) -> None:
        if self._admin is not None:
            self._admin.ensure_filterable_properties(collection_name, property_names)
        else:
            logger.debug("ensure_filterable_properties: no-op for %s", self.__class__.__name__)

    def iter_property_values(self, property_name: str, collection_name: str | None = None) -> Iterator[str]:
        name = self._resolve_collection(collection_name)
        return self._require_admin("iter_property_values").iter_property_values(name, property_name)

    def get_by_id(self, doc_id: str, collection_name: str | None = None) -> Document | None:
        docs = self.get_by_ids([doc_id], collection_name=collection_name)
        return docs[0] if docs else None

    def get_by_ids(self, ids: list[str], collection_name: str | None = None) -> list[Document]:
        if not ids:
            return []
        name = self._resolve_collection(collection_name)
        if self._admin is not None:
            return self._admin.get_by_ids(name, ids)
        store = self.get_vector_store(name)
        return list(store.get_by_ids(ids))

    def filter_by_metadata(
        self,
        filters: Any,
        limit: int = 100,
        collection_name: str | None = None,
        *,
        raise_on_error: bool = False,
        **kwargs: Any,
    ) -> list[Document]:
        """Fetch documents matching metadata filters without semantic search.

        Args:
            filters: Mongo-style filter dict, native backend filter, or `None`.
            limit: Maximum number of documents to return.
            collection_name: Target collection name; defaults to the adapter default.
            raise_on_error: If True, propagate backend query errors instead of
                returning an empty list.
            **kwargs: Extra arguments forwarded to the backend admin query.

        Returns:
            Matching `Document` objects.
        """
        name = self._resolve_collection(collection_name)
        native_filters = self.normalize_filters(filters)
        return self._require_admin("filter_by_metadata").filter_by_metadata(
            name,
            native_filters,
            limit=limit,
            raise_on_error=raise_on_error,
            **kwargs,
        )

    def delete_by_filter(self, filters: Any, collection_name: str | None = None) -> int:
        """Delete documents matching metadata filters.

        Args:
            filters: Mongo-style filter dict or native backend filter.
            collection_name: Target collection name; defaults to the adapter default.

        Returns:
            Number of deleted documents.
        """
        name = self._resolve_collection(collection_name)
        native_filters = self.normalize_filters(filters)
        return self._require_admin("delete_by_filter").delete_by_filter(name, native_filters)

    def update_metadata(self, doc_id: str, metadata: dict[str, Any], collection_name: str | None = None) -> bool:
        """Patch metadata on a single document without re-embedding.

        Args:
            doc_id: Target document ID.
            metadata: Metadata fields to update.
            collection_name: Target collection name; defaults to the adapter default.

        Returns:
            True if the metadata update succeeded, False otherwise.
        """
        name = self._resolve_collection(collection_name)
        return self._require_admin("update_metadata").update_metadata(name, doc_id, metadata)

    def batch_update_properties(self, doc_ids: list[str], update_data: dict[str, Any], collection_name: str) -> int:
        """Patch metadata across multiple documents without re-embedding.

        Args:
            doc_ids: Target document IDs.
            update_data: Metadata fields to apply to each document.
            collection_name: Target collection name.

        Returns:
            Number of documents successfully updated.
        """
        return self._require_admin("batch_update_properties").batch_update_properties(
            collection_name, doc_ids, update_data
        )

    def describe(self) -> dict[str, Any]:
        """Return adapter metadata and sanitized config."""
        with self._stores_lock:
            initialized = list(self._stores.keys())
        sanitized_config = {
            k: v for k, v in self.config.items() if not any(tok in k.lower() for tok in _SENSITIVE_CONFIG_TOKENS)
        }
        return {
            "type": type(self).__name__,
            "default_collection": self._default_collection,
            "initialized_collections": initialized,
            "config": sanitized_config,
        }

"""Weaviate v4 vector store adapter backed by LangChain `WeaviateVectorStore`."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore
from weaviate import WeaviateClient
from weaviate.classes.query import FilterReturn
from weaviate.collections import Collection

from ..adapters.adapter import VectorStoreAdapter
from ..config.config import RerankConfig, WeaviateConfig
from .weaviate import WeaviateClientManager, WeaviateCollectionAdmin, WeaviateFilterTranslator

if TYPE_CHECKING:
    from weaviate.collections.classes.config_vectors import _VectorConfigCreate

logger = logging.getLogger(__name__)


class WeaviateStore(VectorStoreAdapter):
    """Weaviate v4 gateway composing `WeaviateVectorStore` with admin and filter helpers.

    Connections are created lazily on first use and shared across collections.
    Call `close()` or use the store as a context manager (`with WeaviateStore(...) as store:`)
    to release HTTP and gRPC connection pools on shutdown.
    """

    def __init__(
        self,
        embedding: Embeddings | None,
        config: WeaviateConfig | dict[str, Any],
        embedding_config: dict[str, Any] | None = None,
        rerank_config: RerankConfig | dict[str, Any] | None = None,
    ):
        """Initialize the Weaviate v4 vector store adapter.

        Args:
            embedding: LangChain `Embeddings` instance for client-side vectorization,
                or `None` for metadata-only operations.
            config: Typed `WeaviateConfig` or raw connection dictionary.
            embedding_config: Optional metadata describing the active embedding model.
            rerank_config: Optional typed `RerankConfig` or dict passed to `RerankService`.
        """
        self._client_manager = WeaviateClientManager(config)
        self._weaviate_admin = WeaviateCollectionAdmin(
            get_client=lambda: self._get_client(),
            get_collection=lambda name: self.get_collection(name),
            on_close=self._client_manager.close,
            is_ready=self._client_manager.is_ready,
        )
        super().__init__(
            embedding=embedding,
            config=self._client_manager.config,
            embedding_config=embedding_config,
            rerank_config=rerank_config,
            store_factory=self._build_weaviate_vector_store,
            admin=self._weaviate_admin,
            filter_translator=WeaviateFilterTranslator(),
            filter_kwarg="filters",
        )

    @property
    def _client(self) -> WeaviateClient | None:
        return self._client_manager._client

    @_client.setter
    def _client(self, value: WeaviateClient | None) -> None:
        self._client_manager._client = value

    def _get_client(self) -> WeaviateClient:
        return self._client_manager.get_client()

    @staticmethod
    def hybrid_relevance_score_fn(score: float | None) -> float:
        """Clamp Weaviate's higher-is-better hybrid score onto `[0.0, 1.0]`."""
        if score is None or isinstance(score, bool):
            return 0.0
        value = float(score)
        if not math.isfinite(value):
            return 0.0
        return max(0.0, min(1.0, value))

    def get_vectorizer_config(self) -> _VectorConfigCreate:
        """Return BYOV `Vectors.self_provided()` config for new collections."""
        return self._weaviate_admin.get_vectorizer_config()

    def _build_weaviate_vector_store(self, collection_name: str) -> VectorStore:
        from langchain_weaviate import WeaviateVectorStore

        self._weaviate_admin.ensure_collection(collection_name)
        return WeaviateVectorStore(
            client=self._get_client(),
            index_name=collection_name,
            text_key="content",
            embedding=self.embedding,
            relevance_score_fn=self.hybrid_relevance_score_fn,
        )

    def _default_search_kwargs(self) -> dict[str, Any]:
        """Request UUIDs so `Document.id` is populated on every search."""
        return {"return_uuids": True}

    def get_collection(self, collection_name: str | None = None) -> Collection[Any, Any]:
        """Return a Weaviate collection handle, verifying existence when uncached.

        Args:
            collection_name: Physical collection name; defaults to the adapter's
                configured default collection.

        Returns:
            Weaviate `Collection` handle.

        Raises:
            RuntimeError: If the collection does not exist.
        """
        name = self._resolve_collection(collection_name)
        client = self._get_client()
        if name in self._stores or self.collection_exists(name):
            return client.collections.get(name)
        raise RuntimeError(f"Failed to get collection: {name}")

    def add_documents(self, documents: list[Document], collection_name: str | None = None, **kwargs: Any) -> list[str]:
        """Embed documents client-side and insert via chunked gRPC `insert_many`.

        Args:
            documents: LangChain `Document` objects to index.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Optional `ids` / `uuids` (explicit IDs aligned with `documents`)
                and `tenant` (Weaviate multi-tenancy name).

        Returns:
            Normalized UUID strings for the inserted documents.

        Raises:
            ValueError: If explicit `ids`/`uuids` length does not match `documents`.
            RuntimeError: If Weaviate reports batch write errors.
        """
        if not documents:
            return []
        name = self._resolve_collection(collection_name)
        self.get_vector_store(name)
        vectors = self.embedding.embed_documents([doc.page_content for doc in documents]) if self.embedding else None
        explicit_ids = kwargs.get("ids") if "ids" in kwargs else kwargs.get("uuids")
        return self._weaviate_admin.insert_documents(
            name,
            documents,
            vectors,
            ids=explicit_ids,
            tenant=kwargs.get("tenant"),
        )

    def hybrid_search(
        self,
        query: str,
        k: int = 10,
        alpha: float = 0.5,
        filters: dict[str, Any] | FilterReturn | None = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run hybrid BM25 + vector search, falling back to `near_vector` on failure.

        Args:
            query: Search query text.
            k: Maximum number of documents to return.
            alpha: Weight between pure BM25 (`0.0`) and pure vector search (`1.0`).
            filters: Mongo-style filter dict, native Weaviate filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra keyword arguments forwarded to Weaviate search.

        Returns:
            Matching LangChain `Document` objects with `id` and `metadata["_score"]`.
        """
        native_filters = self.normalize_filters(filters)
        try:
            return self._scored_search_native(
                query,
                k=k,
                native_filters=native_filters,
                collection_name=collection_name,
                extra_kwargs={**kwargs, "alpha": alpha},
            )
        except Exception as e:
            logger.error("Hybrid search failed: %s; falling back to pure vector search", e)
            return self.near_vector(query=query, k=k, filters=native_filters, collection_name=collection_name, **kwargs)

    def near_vector(
        self,
        query: str,
        k: int = 10,
        filters: dict[str, Any] | FilterReturn | None = None,
        collection_name: str | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run pure vector similarity search (`alpha=1.0`).

        Args:
            query: Search query text embedded client-side.
            k: Maximum number of documents to return.
            filters: Mongo-style filter dict, native Weaviate filter, or `None`.
            collection_name: Target collection name; defaults to the adapter default.
            **kwargs: Extra keyword arguments forwarded to Weaviate search.

        Returns:
            Matching LangChain `Document` objects, or `[]` if the query fails.
        """
        native_filters = self.normalize_filters(filters)
        try:
            return self._scored_search_native(
                query,
                k=k,
                native_filters=native_filters,
                collection_name=collection_name,
                extra_kwargs={**kwargs, "alpha": 1.0},
            )
        except Exception as e:
            logger.error("Near vector search failed: %s", e)
            return []

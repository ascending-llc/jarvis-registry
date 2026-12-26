import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, TypeVar

from .batch_result import BatchResult
from .client import DatabaseClient, collection_name_for
from .enum.enums import RerankerProvider, SearchType
from .exceptions import RepositoryError
from .protocols import VectorStorable

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=VectorStorable)


def async_wrapper[R](func: Callable[..., R]) -> Callable[..., Awaitable[R]]:
    """Wrap a synchronous repository method with `asyncio.to_thread`."""

    @wraps(func)
    async def wrapper(*args, **kwargs) -> R:
        return await asyncio.to_thread(func, *args, **kwargs)

    wrapper.__name__ = f"a{func.__name__}"
    wrapper.__doc__ = f"Async wrapper for {func.__name__}."
    return wrapper


class Repository[T: VectorStorable]:
    """Generic repository for vector database CRUD and search operations."""

    def __init__(self, db_client: DatabaseClient, model_class: type[T]):
        if not isinstance(model_class, type):
            raise TypeError(f"model_class must be a class, got {type(model_class)}")

        required_attrs = ["COLLECTION_NAME", "from_document", "to_documents"]
        missing_attrs = [attr for attr in required_attrs if not hasattr(model_class, attr)]
        if missing_attrs:
            raise TypeError(
                f"{model_class.__name__} must implement VectorStorable protocol. Missing: {', '.join(missing_attrs)}"
            )

        self.db_client = db_client
        self.model_class = model_class
        # Keyed per collection so swapping to a new generation cannot reuse stale schema state.
        self._known_properties: dict[str, set[str]] = {}
        self._known_properties_lock = threading.Lock()

        logger.debug("Repository initialized for %s -> %s", model_class.__name__, model_class.COLLECTION_NAME)

    @property
    def collection(self) -> str:
        """Physical collection name for the client's current generation.

        Resolved on every call so a `swap_adapter` is picked up without
        reconstructing the repository.
        """
        return self.db_client.collection_name_for(self.model_class.COLLECTION_NAME)

    @property
    def adapter(self):
        """Lazily resolve the read adapter when a vector read runs (never reindex-gated)."""
        return self.db_client.adapter

    @property
    def _write_adapter(self):
        """Resolve the write adapter; raises while an embedding reindex is active."""
        return self.db_client.write_adapter

    def _search_target(self) -> tuple[Any, str]:
        """Return a consistent `(adapter, collection_name)` pair from one atomic snapshot.

        Use this for embedding (near-text / hybrid) search, where the adapter's model and the
        collection generation must agree — reading `self.adapter` and `self.collection` separately
        could straddle a `swap_adapter` and pair an old model with a new generation's collection.
        """
        adapter, config = self.db_client.snapshot()
        return adapter, collection_name_for(self.model_class.COLLECTION_NAME, config.collection_generation)

    def _collection_has_property(self, property_name: str) -> bool:
        """Check whether the backing collection exposes `property_name` (cached once confirmed)."""
        collection = self.collection
        with self._known_properties_lock:
            if property_name in self._known_properties.get(collection, ()):
                return True
        if self.adapter.has_property(collection, property_name):
            with self._known_properties_lock:
                self._known_properties.setdefault(collection, set()).add(property_name)
            return True
        return False

    async def _acollection_has_property(self, property_name: str) -> bool:
        """Async variant of `_collection_has_property`: fast-path cache hit, off-loop on miss."""
        collection = self.collection
        with self._known_properties_lock:
            if property_name in self._known_properties.get(collection, ()):
                return True
        return await asyncio.to_thread(self._collection_has_property, property_name)

    def _clear_known_properties(self, collection_name: str | None = None) -> None:
        """Invalidate cached schema property knowledge (all collections or a single one)."""
        with self._known_properties_lock:
            if collection_name is None:
                self._known_properties.clear()
            else:
                self._known_properties.pop(collection_name, None)

    def _ensure_collection_sync(self) -> bool:
        """Blocking core of `_ensure_collection`; must only run off the event loop."""
        try:
            if self.adapter.collection_exists(self.collection):
                logger.info("Collection '%s' already exists", self.collection)
                return True

            logger.info("Creating collection '%s'...", self.collection)
            store = self._write_adapter.get_vector_store(self.collection)
            if store:
                logger.info("Collection '%s' created successfully", self.collection)
                return True

            logger.error("Failed to create collection '%s'", self.collection)
            return False
        except Exception as e:
            logger.error("Error ensuring collection '%s': %s", self.collection, e, exc_info=True)
            raise

    async def _ensure_collection(self) -> bool:
        """Ensure the backing vector collection exists off the event loop."""
        return await asyncio.to_thread(self._ensure_collection_sync)

    def save(self, instance: T) -> list[str]:
        """Serialize and save a model instance into the vector store.

        Args:
            instance: Domain model implementing `VectorStorable`.

        Returns:
            List of written document IDs.

        Raises:
            RepositoryError: If serialization or backend write fails.
        """
        try:
            docs = instance.to_documents()
            logger.debug("Generated %d documents for saving", len(docs))

            doc_ids = self._write_adapter.add_documents(documents=docs, collection_name=self.collection)

            if doc_ids:
                logger.info(
                    "Saved %d documents for %s (IDs: %d returned)",
                    len(docs),
                    self.model_class.__name__,
                    len(doc_ids),
                )
                return doc_ids

            logger.warning("Save returned empty IDs for %s", self.model_class.__name__)
            return []

        except Exception as e:
            logger.error("Save failed for %s: %s", self.model_class.__name__, e, exc_info=True)
            raise RepositoryError(f"Failed to save {self.model_class.__name__}") from e

    def get(self, doc_id: str) -> dict[str, Any] | None:
        """Fetch a single document by ID and map it via `model_class.from_document`.

        Args:
            doc_id: Vector document UUID.

        Returns:
            Mapped result dict, or `None` if not found or on error.
        """
        try:
            docs = self.adapter.get_by_ids(ids=[doc_id], collection_name=self.collection)
            if docs and len(docs) > 0:
                data = self.model_class.from_document(docs[0])
                logger.debug("Retrieved %s with ID: %s", self.model_class.__name__, doc_id)
                return data

            logger.debug("%s not found: %s", self.model_class.__name__, doc_id)
            return None

        except Exception as e:
            logger.error("Get failed for ID %s: %s", doc_id, e)
            return None

    def delete(self, doc_id: str, is_server_id: bool = True, entity_id_field: str | None = None) -> bool:
        """Delete documents by entity ID or by vector document UUID.

        Args:
            doc_id: Entity ID (when `is_server_id=True`) or vector document UUID.
            is_server_id: If True, look up and delete all chunks matching the entity ID;
                if False, delete the single document with UUID `doc_id`.
            entity_id_field: Optional metadata field name for entity lookup; defaults
                to `self.ENTITY_ID_PROPERTY` or `"server_id"`.

        Returns:
            True if documents were deleted, False if none were found or deletion failed.
        """
        try:
            if is_server_id:
                id_field = entity_id_field or getattr(self, "ENTITY_ID_PROPERTY", "server_id")
                docs = self.adapter.filter_by_metadata(
                    filters={id_field: doc_id}, limit=1000, collection_name=self.collection
                )

                if not docs:
                    logger.warning("No documents found for %s: %s", id_field, doc_id)
                    return False

                doc_ids = [doc.id for doc in docs if doc.id is not None]
                if not doc_ids:
                    logger.warning("No valid doc IDs (all None) for %s=%s", id_field, doc_id)
                    return False
                deleted = self._write_adapter.delete(ids=doc_ids, collection_name=self.collection)
                if deleted is False:
                    logger.warning("Backend delete returned False for %s=%s", id_field, doc_id)
                    return False
                logger.info("Deleted %d documents for %s=%s", len(doc_ids), id_field, doc_id)
                return True
            else:
                deleted = self._write_adapter.delete(ids=[doc_id], collection_name=self.collection)
                if deleted is False:
                    logger.warning("Backend delete returned False for doc_id=%s", doc_id)
                    return False
                logger.debug("Deleted single document: %s", doc_id)
                return True

        except Exception as e:
            logger.error("Delete failed for ID %s: %s", doc_id, e, exc_info=True)
            return False

    def bulk_save(self, instances: list[T]) -> BatchResult:
        """Bulk save multiple model instances and return document-level counts.

        Args:
            instances: Domain model instances to serialize and write in one batch.

        Returns:
            `BatchResult` reporting total, successful, and failed document counts.
        """
        if not instances:
            return BatchResult(total=0, successful=0, failed=0)

        docs: list[Any] = []
        try:
            for inst in instances:
                docs.extend(inst.to_documents())

            doc_ids = self._write_adapter.add_documents(documents=docs, collection_name=self.collection)

            # Counts are document-level: one instance expands to many docs (chunks, tools).
            successful = len(doc_ids) if doc_ids else 0
            total = len(docs)
            failed = total - successful

            logger.info(
                "Bulk saved %d/%d documents for %s instances (success rate: %.1f%%)",
                successful,
                total,
                self.model_class.__name__,
                successful / total * 100 if total else 0.0,
            )

            return BatchResult(total=total, successful=successful, failed=failed)

        except Exception as e:
            logger.error("Bulk save failed: %s", e, exc_info=True)
            docs_failed = len(docs) if docs else len(instances)
            return BatchResult(total=docs_failed, successful=0, failed=docs_failed)

    def delete_by_filter(self, filters: Any) -> int:
        """Delete documents matching `filters`.

        Args:
            filters: Mongo-style filter dict or native backend filter.

        Returns:
            Number of deleted documents (0 if unsupported by the adapter).

        Raises:
            RepositoryError: If the backend delete raises an unexpected error.
        """
        try:
            deleted = self._write_adapter.delete_by_filter(filters=filters, collection_name=self.collection)
            logger.info("Deleted %d %s instances by filter", deleted, self.model_class.__name__)
            return deleted
        except NotImplementedError as e:
            logger.warning("Adapter does not support delete_by_filter: %s", e)
            return 0
        except Exception as e:
            logger.error("Delete by filter failed: %s", e, exc_info=True)
            raise RepositoryError("Failed to delete by filter") from e

    def search(
        self, query: str, search_type: SearchType = SearchType.HYBRID, k: int = 10, filters: Any | None = None
    ) -> list[dict[str, Any]]:
        """Search for matching documents and map each hit via `model_class.from_document`.

        Args:
            query: Search query text.
            search_type: Retrieval strategy (`HYBRID`, `BM25`, `NEAR_TEXT`, `NEAR_VECTOR`).
            k: Maximum number of results to return.
            filters: Optional Mongo-style filter dict or native backend filter.

        Returns:
            Mapped search-result dicts, or `[]` on error.
        """
        try:
            adapter, collection = self._search_target()
            results = adapter.search(
                query=query, search_type=search_type, k=k, filters=filters, collection_name=collection
            )

            instances = []
            for doc in results:
                try:
                    data = self.model_class.from_document(doc)
                    instances.append(data)
                except Exception as e:
                    logger.warning("Failed to convert document to model: %s", e)

            logger.info("Search returned %d %s instances", len(instances), self.model_class.__name__)
            return instances

        except Exception as e:
            logger.error("Search failed: %s", e, exc_info=True)
            return []

    def filter(self, filters: Any, limit: int = 10) -> list[dict[str, Any]]:
        """Filter documents by metadata without semantic search.

        Args:
            filters: Mongo-style filter dict or native backend filter.
            limit: Maximum number of results to return.

        Returns:
            Mapped result dicts, or `[]` on error.
        """
        try:
            results = self.adapter.filter_by_metadata(filters=filters, limit=limit, collection_name=self.collection)

            instances = []
            for doc in results:
                try:
                    data = self.model_class.from_document(doc)
                    instances.append(data)
                except Exception as e:
                    logger.warning("Failed to convert document: %s", e)

            logger.debug("Filter returned %d %s instances", len(instances), self.model_class.__name__)
            return instances

        except Exception as e:
            logger.error("Filter failed: %s", e)
            return []

    def search_with_rerank(
        self,
        query: str,
        k: int = 10,
        candidate_k: int | None = None,
        search_type: SearchType = SearchType.HYBRID,
        filters: Any | None = None,
        reranker_type: RerankerProvider = RerankerProvider.BEDROCK_COHERE,
        reranker_kwargs: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve `candidate_k` hits, rerank them, and return the top `k` mapped results.

        Args:
            query: Search query text.
            k: Maximum number of final reranked results to return.
            candidate_k: Candidate pool size fetched before reranking; defaults to
                `min(k * 3, 100)`.
            search_type: Initial retrieval strategy.
            filters: Optional Mongo-style filter dict or native backend filter.
            reranker_type: Reranker provider enum.
            reranker_kwargs: Optional overrides forwarded to the reranker.

        Returns:
            Mapped reranked result dicts, or `[]` on error.
        """
        try:
            if candidate_k is None:
                candidate_k = min(k * 3, 100)

            adapter, collection = self._search_target()
            results = adapter.search_with_rerank(
                query=query,
                k=k,
                candidate_k=candidate_k,
                search_type=search_type,
                filters=filters,
                reranker_type=reranker_type,
                reranker_kwargs=reranker_kwargs or {},
                collection_name=collection,
            )

            instances = []
            for doc in results:
                try:
                    data = self.model_class.from_document(doc)
                    instances.append(data)
                except Exception as e:
                    logger.warning("Failed to convert document: %s", e)

            logger.info("Rerank search returned %d %s instances", len(instances), self.model_class.__name__)
            return instances

        except Exception as e:
            logger.error("Rerank search failed: %s", e, exc_info=True)
            return []

    asave = async_wrapper(save)
    aget = async_wrapper(get)
    adelete = async_wrapper(delete)
    abulk_save = async_wrapper(bulk_save)
    adelete_by_filter = async_wrapper(delete_by_filter)
    asearch = async_wrapper(search)
    afilter = async_wrapper(filter)
    asearch_with_rerank = async_wrapper(search_with_rerank)

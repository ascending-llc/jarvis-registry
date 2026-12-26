"""Weaviate v4 collection administration helpers."""

from __future__ import annotations

import datetime
import logging
import math
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeGuard
from uuid import uuid4

from langchain_core.documents import Document

import weaviate.classes.config as wvc
from weaviate import WeaviateClient
from weaviate.classes.data import DataObject
from weaviate.classes.query import FilterReturn, MetadataQuery
from weaviate.collections import Collection
from weaviate.outputs.config import CollectionConfig, CollectionConfigSimple
from weaviate.outputs.query import QueryReturn
from weaviate.types import VECTORS
from weaviate.util import get_valid_uuid

if TYPE_CHECKING:
    from weaviate.collections.classes.config_vectors import _VectorConfigCreate

logger = logging.getLogger(__name__)

_TYPE_MAP = {
    "text": wvc.DataType.TEXT,
    "bool": wvc.DataType.BOOL,
}
_PROTECTED_PATCH_FIELDS = frozenset({"collection", "content"})
_INSERT_CHUNK_SIZE = 100


def _serialize_property_value(value: Any) -> Any:
    """Serialize non-JSON-native property values (such as datetimes) for Weaviate."""
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize_property_value(v) for v in value]
    return value


def _sanitize_patch_properties(data: dict[str, Any]) -> dict[str, Any]:
    """Strip reserved/vectorized fields and serialize values for metadata-only patches."""
    return {k: _serialize_property_value(v) for k, v in data.items() if k not in _PROTECTED_PATCH_FIELDS}


def _is_dense_vector(vec: Sequence[int | float] | Sequence[Sequence[int | float]]) -> TypeGuard[Sequence[int | float]]:
    return not vec or isinstance(vec[0], (int, float))


def extract_weaviate_vector(
    vector_map: Mapping[str, Sequence[int | float] | Sequence[Sequence[int | float]]] | None,
) -> VECTORS | None:
    """Return the default or sole named vector from a Weaviate v4 vector map.

    Args:
        vector_map: Mapping returned by `obj.vector`, keyed by vector name.

    Returns:
        Dense vector sequence for 1D vectors, the original map for multi-vectors,
        or `None` when empty or ambiguous across multiple named vectors.
    """
    if not vector_map:
        return None
    if "default" in vector_map:
        vec = vector_map["default"]
        return vec if _is_dense_vector(vec) else vector_map
    if len(vector_map) == 1:
        vec = next(iter(vector_map.values()))
        return vec if _is_dense_vector(vec) else vector_map
    return None


def response_to_documents(response: QueryReturn[Any, Any]) -> list[Document]:
    """Convert a Weaviate v4 query response into LangChain `Document` objects."""
    docs: list[Document] = []
    for obj in response.objects:
        metadata = dict(obj.properties) if obj.properties else {}
        obj_meta = getattr(obj, "metadata", None)
        if obj_meta is not None:
            score = getattr(obj_meta, "score", None)
            distance = getattr(obj_meta, "distance", None)
            if score is not None:
                metadata.setdefault("_score", score)
            if distance is not None:
                metadata.setdefault("_distance", distance)
        docs.append(Document(page_content=metadata.get("content", ""), metadata=metadata, id=str(obj.uuid)))
    return docs


def _is_none_vectorizer(value: Any) -> bool:
    """Return True if a Weaviate vectorizer descriptor explicitly represents `none`."""
    if value is None or value is wvc.Vectorizers.NONE:
        return True
    if isinstance(value, str):
        return value.lower() == "none"
    raw = getattr(value, "value", None)
    return isinstance(raw, str) and raw.lower() == "none"


def _config_has_server_vectorizer(config: CollectionConfig | CollectionConfigSimple) -> bool:
    """Return True if a collection config enables a server-side vectorizer (fail-safe)."""
    vector_config = getattr(config, "vector_config", None)
    if isinstance(vector_config, dict) and vector_config:
        for named_cfg in vector_config.values():
            vec_obj = getattr(named_cfg, "vectorizer", None)
            vec_enum = getattr(vec_obj, "vectorizer", vec_obj)
            if not _is_none_vectorizer(vec_enum):
                return True
        return False

    vectorizer = getattr(config, "vectorizer", None)
    vectorizer_config = getattr(config, "vectorizer_config", None)
    if vectorizer is not None and not _is_none_vectorizer(vectorizer):
        return True
    if vectorizer_config is not None:
        vc_vec = getattr(vectorizer_config, "vectorizer", None)
        if vc_vec is None or not _is_none_vectorizer(vc_vec):
            return True
    return False


class WeaviateCollectionAdmin:
    """Weaviate v4 operational admin paired with LangChain `WeaviateVectorStore`."""

    def __init__(
        self,
        get_client: Callable[[], WeaviateClient],
        get_collection: Callable[[str | None], Collection[Any, Any]] | None = None,
        on_close: Callable[[], None] | None = None,
        is_ready: Callable[[], bool] | None = None,
    ):
        """Initialize the collection admin helper.

        Args:
            get_client: Callable returning the active `WeaviateClient`.
            get_collection: Optional override for resolving a collection handle.
            on_close: Optional callback invoked when `close()` is called.
            is_ready: Optional readiness probe callback (e.g. `WeaviateClientManager.is_ready`).
        """
        self._get_client = get_client
        self._get_collection_override = get_collection
        self._on_close = on_close
        self._is_ready_override = is_ready
        # True for legacy server-vectorized collections (must echo vector on patch); False for BYOV.
        self._needs_vector_on_patch: dict[str, bool] = {}
        self._schema_lock = threading.Lock()

    def _collection_requires_vector_on_patch(self, collection_name: str, collection: Collection[Any, Any]) -> bool:
        with self._schema_lock:
            cached = self._needs_vector_on_patch.get(collection_name)
        if cached is not None:
            return cached
        try:
            config = collection.config.get()
        except Exception as e:
            # Do not cache transient errors so later calls can re-inspect.
            logger.warning(
                "Could not inspect vectorizer for '%s' (%s); echoing stored vector on patch",
                collection_name,
                e,
            )
            return True
        needs_vector = _config_has_server_vectorizer(config)
        with self._schema_lock:
            self._needs_vector_on_patch[collection_name] = needs_vector
        return needs_vector

    def get_vectorizer_config(self) -> _VectorConfigCreate:
        """Return `Vectors.self_provided()` so embeddings are always supplied client-side."""
        return wvc.Configure.Vectors.self_provided()

    def get_collection(self, collection_name: str) -> Collection[Any, Any]:
        """Return a Weaviate collection handle if it exists.

        Args:
            collection_name: Physical Weaviate collection name.

        Returns:
            Weaviate `Collection` handle.

        Raises:
            RuntimeError: If the collection does not exist.
        """
        if self._get_collection_override is not None:
            return self._get_collection_override(collection_name)
        client = self._get_client()
        if self.collection_exists(collection_name):
            return client.collections.get(collection_name)
        raise RuntimeError(f"Failed to get collection: {collection_name}")

    def ensure_collection(self, collection_name: str) -> None:
        client = self._get_client()
        if client.collections.exists(collection_name):
            logger.debug("Collection %s already exists", collection_name)
            return

        try:
            logger.info("Creating collection %s with BYOV (none) vectorizer...", collection_name)
            client.collections.create(
                name=collection_name,
                vector_config=self.get_vectorizer_config(),
                properties=[
                    wvc.Property(name="content", data_type=wvc.DataType.TEXT, description="Main searchable content"),
                ],
            )
            logger.info("Collection %s created successfully", collection_name)
            with self._schema_lock:
                self._needs_vector_on_patch[collection_name] = False
        except Exception as e:
            already_exists = False
            try:
                already_exists = bool(client.collections.exists(collection_name))
            except Exception:
                already_exists = False
            if already_exists:
                logger.warning("Collection %s was created by another process", collection_name)
            else:
                logger.error("Failed to create collection %s: %s", collection_name, e)
                raise

    def collection_exists(self, collection_name: str) -> bool:
        """Return True if the collection exists; propagate transport/auth errors."""
        return bool(self._get_client().collections.exists(collection_name))

    def drop_collection(self, collection_name: str) -> None:
        try:
            self._get_client().collections.delete(collection_name)
            with self._schema_lock:
                self._needs_vector_on_patch.pop(collection_name, None)
            logger.info("Dropped collection '%s'", collection_name)
        except Exception as e:
            logger.error("Failed to drop collection '%s': %s", collection_name, e, exc_info=True)
            raise

    def list_collections(self) -> list[str]:
        """List all collection names; propagate transport/auth errors."""
        collections = self._get_client().collections.list_all()
        if isinstance(collections, dict):
            return list(collections.keys())
        if collections is not None:
            return [c if isinstance(c, str) else getattr(c, "name", str(c)) for c in collections]
        return []

    def has_property(self, collection_name: str, property_name: str) -> bool:
        try:
            collection = self._get_client().collections.get(collection_name)
            config = collection.config.get()
            properties = getattr(config, "properties", None) or []
            for prop in properties:
                name = prop.get("name") if isinstance(prop, dict) else getattr(prop, "name", None)
                if name == property_name:
                    return True
            return False
        except Exception as e:
            if getattr(e, "status_code", None) == 404:
                logger.debug(
                    "Collection '%s' does not exist when checking property '%s'", collection_name, property_name
                )
            else:
                logger.warning("Failed to inspect collection property '%s': %s", property_name, e)
            return False

    def ensure_filterable_properties(
        self,
        collection_name: str,
        property_names: dict[str, str] | list[str],
    ) -> None:
        """Add any missing non-vectorized metadata properties to the collection schema.

        Args:
            collection_name: Physical Weaviate collection name.
            property_names: List of property names (defaulting to `text`) or a
                mapping of `{property_name: type_name}` (`"text"` or `"bool"`).
        """
        props = dict.fromkeys(property_names, "text") if isinstance(property_names, list) else property_names
        collection = self._get_client().collections.get(collection_name)
        try:
            config = collection.config.get()
            existing = {getattr(p, "name", None) for p in (getattr(config, "properties", None) or [])}
        except Exception as e:
            logger.warning("Could not inspect properties for '%s': %s", collection_name, e)
            return

        for name, type_str in props.items():
            if name not in existing:
                data_type = _TYPE_MAP.get(type_str, wvc.DataType.TEXT)
                try:
                    collection.config.add_property(
                        wvc.Property(name=name, data_type=data_type, skip_vectorization=True)
                    )
                    logger.info("Added missing property '%s' (%s) to collection '%s'", name, type_str, collection_name)
                except Exception as e:
                    logger.warning("Could not add property '%s' to '%s': %s", name, collection_name, e)

    def filter_by_metadata(
        self,
        collection_name: str,
        native_filters: FilterReturn | None,
        limit: int = 100,
        *,
        raise_on_error: bool = False,
        **kwargs: Any,
    ) -> list[Document]:
        """Fetch documents matching a native Weaviate metadata filter.

        Args:
            collection_name: Physical Weaviate collection name.
            native_filters: Native Weaviate filter expression, or `None`.
            limit: Maximum number of documents to return.
            raise_on_error: If True, re-raise query exceptions instead of
                returning an empty list.
            **kwargs: Extra keyword arguments forwarded to `fetch_objects`.

        Returns:
            Matching LangChain `Document` objects with `id` populated.
        """
        collection = self.get_collection(collection_name)
        try:
            response = collection.query.fetch_objects(filters=native_filters, limit=limit, **kwargs)
            return response_to_documents(response)
        except Exception as e:
            logger.error("Filter by metadata failed: %s", e)
            if raise_on_error:
                raise
            return []

    def delete_by_filter(self, collection_name: str, native_filters: FilterReturn | None) -> int:
        """Delete objects matching `native_filters`; raise on transport or partial-delete errors."""
        if native_filters is None:
            logger.warning("No valid filters provided for deletion")
            return 0
        collection = self.get_collection(collection_name)
        result = collection.data.delete_many(where=native_filters)
        failed = int(getattr(result, "failed", 0) or 0)
        if failed > 0:
            logger.error(
                "Batch delete failed for %d object(s) in %s (%s succeeded)", failed, collection_name, result.successful
            )
            raise RuntimeError(
                f"Weaviate delete_many failed for {failed} object(s) in {collection_name} ({result.successful} succeeded)"
            )
        logger.info("Deleted %s documents by filter", result.successful)
        return int(result.successful)

    def get_by_ids(self, collection_name: str, ids: list[str]) -> list[Document]:
        """Fetch objects by UUID in chunks; propagate transport/timeout errors."""
        if not ids:
            return []
        collection = self.get_collection(collection_name)
        documents: list[Document] = []
        chunk_size = 100
        for start in range(0, len(ids), chunk_size):
            chunk_ids = ids[start : start + chunk_size]
            response = collection.query.fetch_objects_by_ids(chunk_ids, limit=len(chunk_ids))
            documents.extend(response_to_documents(response))
        return documents

    def iter_property_values(self, collection_name: str, property_name: str) -> Iterator[str]:
        client = self._get_client()
        if not client.collections.exists(collection_name):
            return
        collection = client.collections.get(collection_name)
        for obj in collection.iterator(include_vector=False, return_properties=[property_name]):
            value = obj.properties.get(property_name)
            if value is not None:
                yield str(value)

    def update_metadata(self, collection_name: str, doc_id: str, metadata: dict[str, Any]) -> bool:
        """Patch metadata properties on a single document without re-embedding.

        Reserved and vectorized fields (`collection`, `content`) are stripped.
        On BYOV collections (`Vectorizer.none()`), issues a direct property PATCH;
        on legacy server-vectorized collections, echoes the stored vector to avoid
        server-side re-embedding.

        Args:
            collection_name: Physical Weaviate collection name.
            doc_id: Target object UUID.
            metadata: Property key-value pairs to update.

        Returns:
            True if the update succeeded, False if skipped or failed.
        """
        properties = _sanitize_patch_properties(metadata)
        if not properties:
            logger.warning("No safe metadata fields to update for %s (reserved/content fields excluded)", doc_id)
            return False
        collection = self.get_collection(collection_name)

        update_kwargs: dict[str, Any] = {"uuid": doc_id, "properties": properties}
        if self._collection_requires_vector_on_patch(collection_name, collection):
            # Echo the stored vector on legacy server-vectorized collections to skip re-embedding.
            try:
                obj = collection.query.fetch_object_by_id(doc_id, include_vector=True, return_properties=[])
            except Exception as e:
                logger.warning("Vector fetch failed for %s: %s", doc_id, e)
                return False
            vector = extract_weaviate_vector(obj.vector) if obj is not None else None
            if vector is None:
                logger.warning("No stored vector for %s; skipping metadata update to avoid re-vectorization", doc_id)
                return False
            update_kwargs["vector"] = vector

        try:
            collection.data.update(**update_kwargs)
            logger.info("Updated metadata for document %s: %s", doc_id, list(properties.keys()))
            return True
        except Exception as e:
            logger.error("Metadata update failed: %s", e, exc_info=True)
            return False

    def batch_update_properties(
        self,
        collection_name: str,
        doc_ids: list[str],
        update_data: dict[str, Any],
    ) -> int:
        """Patch metadata properties across multiple documents without re-embedding.

        Strips `collection` and `content`. Uses direct PATCH on BYOV collections
        and chunked vector echo on legacy server-vectorized collections.

        Args:
            collection_name: Physical Weaviate collection name.
            doc_ids: Target object UUIDs.
            update_data: Property key-value pairs to apply to each document.

        Returns:
            Number of documents successfully updated.
        """
        if not doc_ids:
            return 0
        safe_update_data = _sanitize_patch_properties(update_data)
        if not safe_update_data:
            logger.warning("No safe fields to update (reserved/content fields excluded)")
            return 0
        collection = self.get_collection(collection_name)

        updated_count = 0
        failed_count = 0

        if not self._collection_requires_vector_on_patch(collection_name, collection):
            for doc_id in doc_ids:
                try:
                    collection.data.update(uuid=doc_id, properties=safe_update_data)
                    updated_count += 1
                except Exception as e:
                    logger.warning("Failed to update %s: %s", doc_id, e)
                    failed_count += 1
        else:
            # Echo stored vectors in chunks so legacy collections do not trigger server-side re-embedding.
            chunk_size = 100
            for i in range(0, len(doc_ids), chunk_size):
                chunk_ids = doc_ids[i : i + chunk_size]
                try:
                    response = collection.query.fetch_objects_by_ids(
                        chunk_ids, limit=len(chunk_ids), include_vector=True, return_properties=[]
                    )
                except Exception as e:
                    logger.warning(
                        "Vector fetch failed for chunk starting at %d: %s; counting %d failed", i, e, len(chunk_ids)
                    )
                    failed_count += len(chunk_ids)
                    continue

                vectors_by_id = {str(obj.uuid): extract_weaviate_vector(obj.vector) for obj in response.objects}
                for doc_id in chunk_ids:
                    vector = vectors_by_id.get(doc_id)
                    if vector is None:
                        logger.warning("No stored vector for %s; skipping update to avoid re-vectorization", doc_id)
                        failed_count += 1
                        continue
                    try:
                        collection.data.update(uuid=doc_id, properties=safe_update_data, vector=vector)
                        updated_count += 1
                    except Exception as e:
                        logger.warning("Failed to update %s: %s", doc_id, e)
                        failed_count += 1

        logger.info("Batch updated %d/%d documents (failed: %d)", updated_count, len(doc_ids), failed_count)
        return updated_count

    def bm25_search(
        self,
        collection_name: str,
        query: str,
        k: int = 10,
        native_filters: FilterReturn | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run keyword BM25 search with scores normalized onto `[0.0, 1.0)`.

        Raw unbounded BM25 scores are mapped via `s / (1 + s)` into
        `metadata["_score"]` so downstream rankers receive comparable values.

        Args:
            collection_name: Physical Weaviate collection name.
            query: Keyword search query string.
            k: Maximum number of results to return.
            native_filters: Optional native Weaviate filter expression.
            **kwargs: Extra keyword arguments forwarded to `collection.query.bm25`.

        Returns:
            Matching LangChain `Document` objects, or `[]` if the collection is
            missing or the query fails.
        """
        if "return_metadata" not in kwargs:
            kwargs["return_metadata"] = MetadataQuery(score=True)
        try:
            collection = self.get_collection(collection_name)
            response = collection.query.bm25(query=query, limit=k, filters=native_filters, **kwargs)
            docs = response_to_documents(response)
            for doc in docs:
                raw_score = doc.metadata.get("_score")
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                    val = float(raw_score)
                    if math.isfinite(val):
                        doc.metadata["_score"] = (val / (1.0 + val)) if val > 0.0 else 0.0
                    else:
                        doc.metadata.pop("_score", None)
            return docs
        except RuntimeError as e:
            if str(e) == f"Failed to get collection: {collection_name}":
                return []
            logger.error("bm25 search failed: %s", e)
            return []
        except Exception as e:
            logger.error("bm25 search failed: %s", e)
            return []

    def insert_documents(
        self,
        collection_name: str,
        documents: list[Document],
        vectors: list[list[float]] | None = None,
        *,
        ids: list[str] | None = None,
        tenant: str | None = None,
    ) -> list[str]:
        """Insert documents in chunks via stateless gRPC `insert_many`.

        Deterministic UUIDs are normalized with `get_valid_uuid` so re-inserting
        an existing ID updates the object in place.

        Args:
            collection_name: Physical Weaviate collection name.
            documents: LangChain `Document` objects to write.
            vectors: Optional client-computed embeddings aligned with `documents`.
            ids: Optional explicit document IDs aligned with `documents`; falls
                back to `doc.id` or a generated UUID4.
            tenant: Optional Weaviate multi-tenancy name.

        Returns:
            Normalized UUID strings for every inserted document.

        Raises:
            ValueError: If `vectors` or `ids` length does not match `documents`.
            RuntimeError: If Weaviate reports batch insert errors for any chunk.
        """
        if not documents:
            return []
        if vectors is not None and len(vectors) != len(documents):
            raise ValueError(f"Expected {len(documents)} embedding vectors, got {len(vectors)}")
        if ids is not None and len(ids) != len(documents):
            raise ValueError(f"Expected {len(documents)} explicit IDs, got {len(ids)}")

        collection = self.get_collection(collection_name)
        if tenant is not None:
            collection = collection.with_tenant(tenant)

        data_objects: list[DataObject[dict[str, Any], None]] = []
        doc_uuids: list[str] = []
        for idx, doc in enumerate(documents):
            raw_id = ids[idx] if ids is not None else doc.id
            doc_uuid = str(get_valid_uuid(raw_id)) if raw_id is not None else str(uuid4())
            properties = {k: _serialize_property_value(v) for k, v in (doc.metadata or {}).items()}
            properties["content"] = doc.page_content
            data_objects.append(
                DataObject(
                    properties=properties,
                    uuid=doc_uuid,
                    vector=vectors[idx] if vectors is not None else None,
                )
            )
            doc_uuids.append(doc_uuid)

        for start in range(0, len(data_objects), _INSERT_CHUNK_SIZE):
            chunk = data_objects[start : start + _INSERT_CHUNK_SIZE]
            result = collection.data.insert_many(chunk)
            raw_errors = getattr(result, "errors", None) or {}
            if getattr(result, "has_errors", False) or raw_errors:
                error_items = list(raw_errors.items()) if isinstance(raw_errors, dict) else list(enumerate(raw_errors))
                formatted = "; ".join(
                    f"{getattr(err, 'original_uuid', None) or (chunk[i].uuid if isinstance(i, int) and i < len(chunk) else '?')}: "
                    f"{getattr(err, 'message', err)}"
                    for i, err in error_items[:5]
                )
                error_count = len(error_items) or 1
                logger.error(
                    "Weaviate batch insert failed for %d object(s) in %s: %s",
                    error_count,
                    collection_name,
                    formatted,
                )
                raise RuntimeError(f"Weaviate batch insert failed for {error_count} object(s): {formatted}")

        return doc_uuids

    def check_write_errors(self, collection_name: str) -> None:
        """No-op for Weaviate (`insert_documents` inspects per-call `insert_many` results)."""
        return None

    def is_ready(self) -> bool:
        if self._is_ready_override is not None:
            return self._is_ready_override()
        try:
            return bool(self._get_client().is_ready())
        except Exception as e:
            logger.warning("Weaviate readiness check failed: %s", e)
            return False

    def close(self) -> None:
        with self._schema_lock:
            self._needs_vector_on_patch.clear()
        if self._on_close is not None:
            self._on_close()

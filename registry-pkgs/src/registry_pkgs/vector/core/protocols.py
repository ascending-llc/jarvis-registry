"""Protocol contracts for pluggable vector database backends."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from langchain_core.documents import Document

if TYPE_CHECKING:
    from .filters import FilterNode


@runtime_checkable
class FilterTranslator(Protocol):
    """Translate `FilterNode` AST nodes into native backend filters."""

    def is_native(self, filters: Any) -> bool:
        """Return True if `filters` is already a native filter object for this backend."""
        pass

    def translate(self, node: FilterNode) -> Any:
        """Translate a validated `FilterNode` AST into a native backend filter.

        Args:
            node: Parsed filter AST node.

        Returns:
            Backend-native filter object.

        Raises:
            ValueError: If an operator or node type is unsupported by this backend.
        """
        pass


@runtime_checkable
class VectorCollectionAdmin(Protocol):
    """Operational capabilities not standardized by LangChain `VectorStore`.

    Backends implement this protocol alongside a LangChain `VectorStore` factory
    to plug into `VectorStoreAdapter` without subclassing or rewriting repository
    business logic.
    """

    def ensure_collection(self, collection_name: str) -> None:
        """Create the collection if it does not already exist."""
        pass

    def collection_exists(self, collection_name: str) -> bool:
        """Return True if the collection exists in the backend."""
        pass

    def drop_collection(self, collection_name: str) -> None:
        """Delete the collection and all of its objects."""
        pass

    def list_collections(self) -> list[str]:
        """List all collection names in the backend."""
        pass

    def has_property(self, collection_name: str, property_name: str) -> bool:
        """Return True if `property_name` exists in the collection schema."""
        pass

    def ensure_filterable_properties(
        self,
        collection_name: str,
        property_names: dict[str, str] | list[str],
    ) -> None:
        """Ensure metadata fields exist in schema so they can be filtered on.

        Args:
            collection_name: Target collection name.
            property_names: Property names (defaulting to text) or a mapping of
                `{property_name: type_name}`.
        """
        pass

    def filter_by_metadata(
        self,
        collection_name: str,
        native_filters: Any,
        limit: int = 100,
        *,
        raise_on_error: bool = False,
        **kwargs: Any,
    ) -> list[Document]:
        """Fetch documents matching metadata filters without semantic search.

        Args:
            collection_name: Target collection name.
            native_filters: Backend-native filter expression, or `None`.
            limit: Maximum number of documents to return.
            raise_on_error: If True, re-raise backend query failures instead of
                returning an empty list.
            **kwargs: Backend-specific query options.

        Returns:
            Matching LangChain `Document` objects.
        """
        pass

    def delete_by_filter(self, collection_name: str, native_filters: Any) -> int:
        """Delete all documents matching metadata filters.

        Args:
            collection_name: Target collection name.
            native_filters: Backend-native filter expression.

        Returns:
            Number of deleted documents.
        """
        pass

    def get_by_ids(self, collection_name: str, ids: list[str]) -> list[Document]:
        """Fetch multiple documents by ID in batched requests."""
        pass

    def iter_property_values(self, collection_name: str, property_name: str) -> Iterator[str]:
        """Stream a single property's non-None values across the collection using a cursor."""
        pass

    def update_metadata(self, collection_name: str, doc_id: str, metadata: dict[str, Any]) -> bool:
        """Patch metadata on a single document without re-embedding.

        Args:
            collection_name: Target collection name.
            doc_id: Target document ID.
            metadata: Metadata fields to patch.

        Returns:
            True if the update succeeded, False otherwise.
        """
        pass

    def batch_update_properties(
        self,
        collection_name: str,
        doc_ids: list[str],
        update_data: dict[str, Any],
    ) -> int:
        """Patch metadata on multiple documents without re-embedding.

        Args:
            collection_name: Target collection name.
            doc_ids: Target document IDs.
            update_data: Metadata fields to apply to each document.

        Returns:
            Number of documents successfully updated.
        """
        pass

    def check_write_errors(self, collection_name: str) -> None:
        """Inspect and raise if the underlying LangChain batch write recorded silent failures."""
        pass

    def is_ready(self) -> bool:
        """Return True if the backing vector store is reachable and ready."""
        pass

    def close(self) -> None:
        """Release underlying connections and resources."""
        pass


@runtime_checkable
class KeywordSearchable(Protocol):
    """Optional capability protocol for backends with native BM25 keyword search."""

    def bm25_search(
        self,
        collection_name: str,
        query: str,
        k: int = 10,
        native_filters: Any = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run BM25 keyword search and return normalized `Document` objects."""
        pass


@runtime_checkable
class NearTextSearchable(Protocol):
    """Optional capability protocol for backends with server-side text search."""

    def near_text_search(
        self,
        collection_name: str,
        query: str,
        k: int = 10,
        native_filters: Any = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Run text semantic search and return normalized `Document` objects."""
        pass

"""Protocols for models indexed in vector stores."""

from typing import Any, ClassVar, Protocol, runtime_checkable

from langchain_core.documents import Document as LangChainDocument


@runtime_checkable
class VectorStorable(Protocol):
    """Protocol for domain models stored and queried through `Repository`."""

    COLLECTION_NAME: ClassVar[str]
    id: Any

    def to_documents(self) -> list[LangChainDocument]:
        """Serialize this instance into LangChain Documents for indexing."""
        raise NotImplementedError()

    @classmethod
    def from_document(cls, document: LangChainDocument) -> dict[str, Any]:
        """Extract search-result fields from a LangChain Document."""
        raise NotImplementedError()

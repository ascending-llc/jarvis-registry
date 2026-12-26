from enum import Enum, StrEnum


class VectorStoreType(StrEnum):
    """Supported vector store types."""

    WEAVIATE = "weaviate"


class EmbeddingProvider(StrEnum):
    """Supported embedding providers."""

    OPENAI = "openai"
    AWS_BEDROCK = "aws_bedrock"
    AZURE_OPENAI = "azure_openai"


class LLMProvider(StrEnum):
    """LLM provider enum (backward compatibility)."""

    BEDROCK = "bedrock"
    OPENAI = "openai"
    AZURE_OPENAI = "azure_openai"
    ANTHROPIC = "anthropic"
    COHERE = "cohere"
    HUGGINGFACE = "huggingface"
    LOCAL = "local"


class SearchType(Enum):
    """Supported vector search strategies."""

    NEAR_TEXT = "near_text"
    BM25 = "bm25"
    HYBRID = "hybrid"
    SIMILARITY_STORE = "similarity_store"
    NEAR_VECTOR = "near_vector"


class RerankerProvider(StrEnum):
    """Supported reranker providers."""

    BEDROCK_COHERE = "bedrock_cohere"

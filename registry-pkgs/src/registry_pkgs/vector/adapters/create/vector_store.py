import importlib

from langchain_core.embeddings import Embeddings

from ... import BackendConfig, DependencyMissingError
from ...adapters.adapter import VectorStoreAdapter
from ...adapters.factory import register_vector_store_creator
from ...backends.weaviate_store import WeaviateStore
from ...config import WeaviateConfig
from ...enum.enums import VectorStoreType


@register_vector_store_creator(VectorStoreType.WEAVIATE)
def create_weaviate_adapter(config: BackendConfig, embedding: Embeddings | None) -> VectorStoreAdapter:
    """Create a configured `WeaviateStore` adapter from `BackendConfig`.

    Args:
        config: Top-level vector backend configuration containing `WeaviateConfig`.
        embedding: LangChain `Embeddings` instance for client-side vectorization.

    Returns:
        Initialized `WeaviateStore` instance.

    Raises:
        ValueError: If `config.vector_store_config` is not a `WeaviateConfig`.
        DependencyMissingError: If `langchain_weaviate` is not installed.
    """
    try:
        importlib.import_module("langchain_weaviate")
        vector_store_config = config.vector_store_config
        if not isinstance(vector_store_config, WeaviateConfig):
            raise ValueError("Expected WeaviateConfig")

        return WeaviateStore(
            embedding=embedding,
            config=vector_store_config,
            embedding_config=config.get_embedding_model_config_dict(),
            rerank_config=config.rerank_config,
        )

    except ImportError as e:
        raise DependencyMissingError(
            "langchain_weaviate",
            "Required database package 'langchain_weaviate' is not installed. "
            "Please install it with: pip install langchain_weaviate",
        ) from e

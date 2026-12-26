import re

from pydantic import BaseModel, Field

from ...core.config import VectorConfig
from ..enum.enums import EmbeddingProvider, VectorStoreType


def extract_azure_resource_name(endpoint: str) -> str:
    """Derive the Azure OpenAI resource name from its endpoint URL."""
    match = re.match(r"https://([^./]+)\.openai\.azure\.com(?:/|$)", endpoint)
    if not match:
        raise ValueError("Failed to extract resource_name from endpoint. Expected a *.openai.azure.com URL.")
    return match.group(1)


class VectorStoreConfig(BaseModel):
    """Base class for vector store configuration."""

    type: VectorStoreType

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "VectorStoreConfig":
        """Create config instance from shared vector config."""
        raise NotImplementedError(f"{cls.__name__} must implement from_vector_config")


class EmbeddingModelConfig(BaseModel):
    """Base class for embedding model configuration."""

    provider: EmbeddingProvider

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "EmbeddingModelConfig":
        """Create config instance from shared vector config."""
        raise NotImplementedError(f"{cls.__name__} must implement from_vector_config")


# Registry for configuration classes
_VECTOR_STORE_REGISTRY: dict[str, type[VectorStoreConfig]] = {}
_EMBEDDING_MODEL_REGISTRY: dict[str, type[EmbeddingModelConfig]] = {}


def register_vector_store_config(name: VectorStoreType | str):
    """Decorator to register vector store config class."""

    def decorator(config_class: type[VectorStoreConfig]):
        # Extract string value from enum if needed
        key = name.value if isinstance(name, VectorStoreType) else name
        _VECTOR_STORE_REGISTRY[key] = config_class
        return config_class

    return decorator


def register_embedding_model_config(name: EmbeddingProvider | str):
    """Decorator to register embedding model config class."""

    def decorator(config_class: type[EmbeddingModelConfig]):
        # Extract string value from enum if needed
        key = name.value if isinstance(name, EmbeddingProvider) else name
        _EMBEDDING_MODEL_REGISTRY[key] = config_class
        return config_class

    return decorator


def get_vector_store_config_class(name: str) -> type[VectorStoreConfig]:
    """Get vector store config class by name."""
    if name not in _VECTOR_STORE_REGISTRY:
        available = list(_VECTOR_STORE_REGISTRY.keys())
        raise ValueError(f"Unknown vector store type: {name}. Available: {available}")
    return _VECTOR_STORE_REGISTRY[name]


def get_embedding_model_config_class(name: str) -> type[EmbeddingModelConfig]:
    """Get embedding model config class by name."""
    if name not in _EMBEDDING_MODEL_REGISTRY:
        available = list(_EMBEDDING_MODEL_REGISTRY.keys())
        raise ValueError(f"Unknown embedding provider: {name}. Available: {available}")
    return _EMBEDDING_MODEL_REGISTRY[name]


def get_registered_vector_stores() -> list:
    """Get list of registered vector store types."""
    return list(_VECTOR_STORE_REGISTRY.keys())


def get_registered_embedding_models() -> list:
    """Get list of registered embedding providers."""
    return list(_EMBEDDING_MODEL_REGISTRY.keys())


def build_vector_store_config(config: VectorConfig) -> "VectorStoreConfig":
    """Validate ``config.vector_store_type`` and build its VectorStoreConfig.

    Shared by ``BackendConfig.from_vector_config`` (env-driven path) and any caller that
    assembles a ``BackendConfig`` from a non-default embedding source (e.g. a ``ModelSource``)
    but still needs the same vector-store resolution.
    """
    vector_store_type = config.vector_store_type
    if not vector_store_type or vector_store_type.strip() == "":
        raise ValueError(
            "vector_store_type must be set in the supplied vector config. "
            f"Valid values: {', '.join(get_registered_vector_stores())}"
        )

    vector_store_type = vector_store_type.strip().lower()
    if vector_store_type not in get_registered_vector_stores():
        raise ValueError(
            f"Unsupported vector_store_type: '{vector_store_type}'. "
            f"Supported: {', '.join(get_registered_vector_stores())}"
        )

    return get_vector_store_config_class(vector_store_type).from_vector_config(config)


@register_vector_store_config(VectorStoreType.WEAVIATE)
class WeaviateConfig(VectorStoreConfig):
    """Weaviate vector store configuration."""

    host: str = Field(description="Weaviate host")
    port: int = Field(description="Weaviate port")
    grpc_port: int = Field(default=50051, description="Weaviate gRPC port")
    http_secure: bool = Field(default=False, description="Use HTTPS for Weaviate HTTP connections")
    grpc_secure: bool = Field(default=False, description="Use TLS for Weaviate gRPC connections")
    init_timeout: int = Field(default=100, gt=0, description="Weaviate client init timeout in seconds")
    query_timeout: int = Field(default=300, gt=0, description="Weaviate query timeout in seconds")
    insert_timeout: int = Field(default=200, gt=0, description="Weaviate insert/batch timeout in seconds")
    api_key: str | None = Field(default=None, description="API key")

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "WeaviateConfig":
        """Create Weaviate config from explicit vector config."""
        host = config.weaviate_host
        port = config.weaviate_port
        grpc_port = config.weaviate_grpc_port

        if not host or not host.strip():
            raise ValueError("weaviate_host must be set in the supplied vector config")
        if not port:
            raise ValueError("weaviate_port must be set in the supplied vector config")

        port_int = int(port)
        if port_int <= 0 or port_int > 65535:
            raise ValueError(f"WEAVIATE_PORT must be between 1-65535, got: {port_int}")

        grpc_port_int = int(grpc_port)
        if grpc_port_int <= 0 or grpc_port_int > 65535:
            raise ValueError(f"WEAVIATE_GRPC_PORT must be between 1-65535, got: {grpc_port_int}")

        return cls(
            type=VectorStoreType.WEAVIATE,
            host=host.strip(),
            port=port_int,
            grpc_port=grpc_port_int,
            http_secure=config.weaviate_http_secure,
            grpc_secure=config.weaviate_grpc_secure,
            init_timeout=config.weaviate_init_timeout,
            query_timeout=config.weaviate_query_timeout,
            insert_timeout=config.weaviate_insert_timeout,
            api_key=config.weaviate_api_key,
        )


@register_embedding_model_config(EmbeddingProvider.OPENAI)
class OpenAIEmbeddingConfig(EmbeddingModelConfig):
    """OpenAI embedding model configuration."""

    api_key: str = Field(description="OpenAI API key")
    model: str = Field(description="Model name")
    base_url: str | None = Field(default=None, description="Override API base URL (proxy/regional endpoint)")

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "OpenAIEmbeddingConfig":
        """Create OpenAI config from explicit vector config."""
        api_key = config.openai_api_key
        model = config.openai_model

        if not api_key or api_key.strip() == "":
            raise ValueError("openai_api_key must be set in the supplied vector config")

        if not model or model.strip() == "":
            model = "text-embedding-3-small"

        return cls(provider=EmbeddingProvider.OPENAI, api_key=api_key.strip(), model=model.strip())


@register_embedding_model_config(EmbeddingProvider.AWS_BEDROCK)
class BedrockEmbeddingConfig(EmbeddingModelConfig):
    """AWS Bedrock embedding model configuration."""

    region: str = Field(description="AWS region")
    model: str = Field(description="Bedrock model ID")
    access_key_id: str | None = Field(default=None, description="AWS access key ID")
    secret_access_key: str | None = Field(default=None, description="AWS secret access key")
    session_token: str | None = Field(default=None, description="AWS session token")

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "BedrockEmbeddingConfig":
        """Create AWS Bedrock config from explicit vector config."""
        region = config.aws_region
        model = config.embedding_model

        if not region or region.strip() == "":
            raise ValueError("aws_region must be set in the supplied vector config")

        region = region.strip()

        if not model or model.strip() == "":
            model = "amazon.titan-embed-text-v2:0"

        return cls(
            provider=EmbeddingProvider.AWS_BEDROCK,
            region=region,
            model=model.strip(),
            access_key_id=config.aws_access_key_id,
            secret_access_key=config.aws_secret_access_key,
            session_token=config.aws_session_token,
        )


@register_embedding_model_config(EmbeddingProvider.AZURE_OPENAI)
class AzureOpenAIEmbeddingConfig(EmbeddingModelConfig):
    """Azure OpenAI embedding model configuration."""

    api_key: str = Field(description="Azure OpenAI API key")
    endpoint: str = Field(description="Azure OpenAI endpoint URL")
    api_version: str = Field(description="Azure OpenAI API version")
    resource_name: str = Field(description="Azure OpenAI resource name")
    deployment_name: str = Field(description="Azure OpenAI deployment name")

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "AzureOpenAIEmbeddingConfig":
        """Create Azure OpenAI config from explicit vector config."""
        api_key = config.azure_openai_api_key
        endpoint = config.azure_openai_endpoint
        api_version = config.azure_openai_api_version
        resource_name = config.azure_openai_resource_name
        deployment_name = config.azure_openai_embedding_deployment

        # Required validation
        if not api_key or api_key.strip() == "":
            raise ValueError(
                "azure_openai_api_key must be set in the supplied vector config. "
                "Please set the AZURE_OPENAI_API_KEY environment variable."
            )

        if not endpoint or endpoint.strip() == "":
            raise ValueError(
                "azure_openai_endpoint must be set in the supplied vector config. "
                "Please set the AZURE_OPENAI_ENDPOINT environment variable."
            )

        if not deployment_name or deployment_name.strip() == "":
            raise ValueError(
                "azure_openai_embedding_deployment must be set in the supplied vector config. "
                "Please set the AZURE_OPENAI_EMBEDDING_DEPLOYMENT environment variable."
            )

        # Endpoint format validation
        endpoint = endpoint.strip()
        if not endpoint.startswith("https://"):
            raise ValueError("azure_openai_endpoint must start with 'https://'")

        if not endpoint.endswith(".openai.azure.com") and not endpoint.endswith(".openai.azure.com/"):
            raise ValueError("azure_openai_endpoint must be a valid Azure OpenAI endpoint (*.openai.azure.com)")

        # Extract resource_name from endpoint if not provided
        if not resource_name or resource_name.strip() == "":
            resource_name = extract_azure_resource_name(endpoint)

        # API version validation
        if not api_version or api_version.strip() == "":
            api_version = "2024-06-01"

        return cls(
            provider=EmbeddingProvider.AZURE_OPENAI,
            api_key=api_key.strip(),
            endpoint=endpoint.rstrip("/"),
            api_version=api_version.strip(),
            resource_name=resource_name.strip(),
            deployment_name=deployment_name.strip(),
        )


class RerankConfig(BaseModel):
    """Bedrock Cohere rerank configuration.

    AWS region and credentials come from the top-level ``aws_*`` fields of
    ``VectorConfig`` so reranking is independent of the embedding provider
    (rerank can run on Bedrock even when embeddings use OpenAI/Azure). On EKS the
    credentials are typically left empty so the default credential chain (IRSA) is used.
    """

    enabled: bool = Field(default=True, description="Enable reranking on vector search")
    model_id: str = Field(default="cohere.rerank-v3-5:0", description="Bedrock Cohere rerank model ID")
    region: str = Field(default="us-east-1", description="AWS region (used to build the model ARN)")
    access_key_id: str | None = Field(default=None, description="AWS access key ID")
    secret_access_key: str | None = Field(default=None, description="AWS secret access key")
    session_token: str | None = Field(default=None, description="AWS session token")

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "RerankConfig":
        """Create rerank config from explicit vector config."""
        model_id = config.rerank_model_id.strip() if config.rerank_model_id else ""
        if not model_id:
            model_id = "cohere.rerank-v3-5:0"
        return cls(
            enabled=config.rerank_enabled,
            model_id=model_id,
            region=config.aws_region,
            access_key_id=config.aws_access_key_id,
            secret_access_key=config.aws_secret_access_key,
            session_token=config.aws_session_token,
        )


class BackendConfig(BaseModel):
    """Unified backend configuration."""

    vector_store_config: VectorStoreConfig
    embedding_model_config: EmbeddingModelConfig
    rerank_config: RerankConfig = Field(default_factory=RerankConfig)
    # Generation this backend reads/writes; None = legacy base names, else suffixes every name.
    collection_generation: str | None = None

    @classmethod
    def from_vector_config(cls, config: VectorConfig) -> "BackendConfig":
        """
        Create unified backend config from an explicit vector config model.

        Required fields:
        - vector_store_type: weaviate
        - embedding_provider: openai | aws_bedrock | azure_openai

        Raises:
            ValueError: If required fields are missing or invalid
        """
        embedding_provider = config.embedding_provider

        # Required validation
        if not embedding_provider or embedding_provider.strip() == "":
            raise ValueError(
                "embedding_provider must be set in the supplied vector config. "
                f"Valid values: {', '.join(get_registered_embedding_models())}"
            )

        # Normalize
        embedding_provider = embedding_provider.strip().lower()

        # Validate against registered types
        if embedding_provider not in get_registered_embedding_models():
            raise ValueError(
                f"Unsupported embedding_provider: '{embedding_provider}'. "
                f"Supported: {', '.join(get_registered_embedding_models())}"
            )

        # Create configs
        embedding_class = get_embedding_model_config_class(embedding_provider)

        return cls(
            vector_store_config=build_vector_store_config(config),
            embedding_model_config=embedding_class.from_vector_config(config),
            rerank_config=RerankConfig.from_vector_config(config),
        )

    @property
    def vector_store_type(self) -> str:
        """Get vector store type."""
        return self.vector_store_config.type

    @property
    def embedding_provider(self) -> str:
        """Get embedding provider."""
        return self.embedding_model_config.provider

    def get_vector_store_config_dict(self) -> dict:
        """Get vector store config as dictionary."""
        return self.vector_store_config.model_dump()

    def get_embedding_model_config_dict(self) -> dict:
        """Get embedding model config as dictionary."""
        return self.embedding_model_config.model_dump()

    def get_rerank_config_dict(self) -> dict:
        """Get rerank config as dictionary."""
        return self.rerank_config.model_dump()

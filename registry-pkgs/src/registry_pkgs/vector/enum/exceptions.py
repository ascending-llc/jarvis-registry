from langchain_core.exceptions import LangChainException


class DependencyMissingError(LangChainException):
    """Raised when a required backend dependency package is not installed."""

    def __init__(self, package_name: str, message: str | None = None):
        if message is None:
            message = (
                f"Required package '{package_name}' is not installed.\n"
                f"Install with: pip install {package_name}\n"
                f"   or: uv add {package_name}"
            )
        super().__init__(message)
        self.package_name = package_name


class UnsupportedBackendError(LangChainException):
    """Raised when an unsupported vector store or embedding backend is requested."""

    def __init__(self, backend_name: str, supported_backends: list[str] | None = None):
        if supported_backends is None:
            from .enums import VectorStoreType

            supported_backends = [e.value for e in VectorStoreType]

        message = (
            f"Unsupported database backend: '{backend_name}'\n"
            f"Supported backends: {', '.join(supported_backends)}\n"
            f"Set VECTOR_STORE_TYPE or EMBEDDING_PROVIDER in .env file"
        )
        super().__init__(message)
        self.backend_name = backend_name
        self.supported_backends = supported_backends

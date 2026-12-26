"""Thread-safe Weaviate v4 client connection lifecycle manager."""

from __future__ import annotations

import logging
import threading
from typing import Any

import weaviate
from weaviate import WeaviateClient
from weaviate.auth import AuthApiKey
from weaviate.classes.init import AdditionalConfig, Timeout

from ...config.config import WeaviateConfig
from ...enum.enums import VectorStoreType

logger = logging.getLogger(__name__)

_NON_NULLABLE_WEAVIATE_FIELDS = frozenset(
    {
        "type",
        "host",
        "port",
        "grpc_port",
        "http_secure",
        "grpc_secure",
        "init_timeout",
        "query_timeout",
        "insert_timeout",
    }
)


class WeaviateClientManager:
    """Manage a lazy, thread-safe Weaviate v4 client connection.

    The underlying connection is established on first access to `get_client()`.
    Callers are responsible for calling `close()` when shutting down to release
    HTTP and gRPC connection pools.
    """

    def __init__(self, config: WeaviateConfig | dict[str, Any]):
        """Initialize the client manager with connection parameters.

        Args:
            config: Typed `WeaviateConfig` or raw connection dictionary. Defaults
                are resolved through `WeaviateConfig` as the single source of truth.
        """
        if isinstance(config, WeaviateConfig):
            self.settings = config
            self.config: dict[str, Any] = config.model_dump()
        else:
            self.config = dict(config)
            cleaned = {k: v for k, v in config.items() if not (v is None and k in _NON_NULLABLE_WEAVIATE_FIELDS)}
            self.settings = WeaviateConfig.model_validate(
                {"type": VectorStoreType.WEAVIATE, "host": "localhost", "port": 8080, **cleaned}
            )
        self._client: WeaviateClient | None = None
        self._lock = threading.Lock()

    def _connect(self) -> WeaviateClient:
        cfg = self.settings
        auth = AuthApiKey(cfg.api_key) if cfg.api_key else None
        additional_config = AdditionalConfig(
            timeout=Timeout(
                init=cfg.init_timeout,
                query=cfg.query_timeout,
                insert=cfg.insert_timeout,
            )
        )

        if cfg.http_secure or cfg.grpc_secure:
            return weaviate.connect_to_custom(
                http_host=cfg.host,
                http_port=cfg.port,
                http_secure=cfg.http_secure,
                grpc_host=cfg.host,
                grpc_port=cfg.grpc_port,
                grpc_secure=cfg.grpc_secure,
                auth_credentials=auth,
                additional_config=additional_config,
            )
        return weaviate.connect_to_local(
            host=cfg.host,
            port=cfg.port,
            grpc_port=cfg.grpc_port,
            auth_credentials=auth,
            additional_config=additional_config,
        )

    def get_client(self) -> WeaviateClient:
        """Return the singleton Weaviate client, connecting lazily on first use.

        Returns:
            Connected Weaviate v4 client instance.
        """
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                self._client = self._connect()
            return self._client

    def is_ready(self) -> bool:
        """Return True if the Weaviate server is reachable and ready."""
        try:
            return bool(self.get_client().is_ready())
        except Exception as e:
            logger.warning("Weaviate readiness check failed: %s", e)
            return False

    def close(self) -> None:
        """Close the client connection and clear the cached reference.

        Safe to call multiple times or before a connection has been established.
        """
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

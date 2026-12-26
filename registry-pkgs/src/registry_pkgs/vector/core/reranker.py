"""Backend-agnostic reranking service built on LangChain document compressors."""

from __future__ import annotations

import logging
import threading
from typing import Any

from botocore.client import BaseClient
from langchain_aws.utils import create_aws_client
from langchain_core.documents import Document
from pydantic import SecretStr

from ..config.config import RerankConfig
from ..retrievers.reranker import create_reranker

logger = logging.getLogger(__name__)

_NON_NULLABLE_RERANK_FIELDS = frozenset({"enabled", "model_id", "region"})


class RerankService:
    """Execute document reranking with a cached Bedrock client."""

    def __init__(self, rerank_config: RerankConfig | dict[str, Any] | None = None):
        self.config: dict[str, Any] = (
            rerank_config.model_dump() if isinstance(rerank_config, RerankConfig) else dict(rerank_config or {})
        )
        self._bedrock_client: BaseClient | None = None
        self._lock = threading.Lock()

    def update_config(self, rerank_config: RerankConfig | dict[str, Any] | None) -> None:
        """Replace rerank configuration and invalidate any cached Bedrock client."""
        with self._lock:
            self.config = (
                rerank_config.model_dump() if isinstance(rerank_config, RerankConfig) else dict(rerank_config or {})
            )
            self._bedrock_client = None

    def _resolved_config(self) -> RerankConfig:
        """Resolve current config dict with `RerankConfig` defaults as the single source of truth."""
        cleaned = {k: v for k, v in self.config.items() if not (v is None and k in _NON_NULLABLE_RERANK_FIELDS)}
        return RerankConfig.model_validate(cleaned)

    @property
    def enabled(self) -> bool:
        """Whether reranking is enabled (defaults to True when unset)."""
        return bool(self.config.get("enabled", True))

    def build_bedrock_rerank_kwargs(self, top_n: int) -> dict[str, Any]:
        """Build kwargs for `create_reranker` from the resolved rerank config.

        Args:
            top_n: Maximum number of documents requested from the reranker.

        Returns:
            Keyword argument dictionary for `create_reranker`.
        """
        cfg = self._resolved_config()
        return {
            "region": cfg.region,
            "model_id": cfg.model_id,
            "access_key_id": cfg.access_key_id,
            "secret_access_key": cfg.secret_access_key,
            "session_token": cfg.session_token,
            "top_n": top_n,
        }

    def get_bedrock_client(self) -> BaseClient:
        """Return a cached `bedrock-agent-runtime` client, creating it lazily."""
        if self._bedrock_client is None:
            with self._lock:
                if self._bedrock_client is None:
                    cfg = self._resolved_config()
                    cred_kwargs: dict[str, Any] = {}
                    if cfg.access_key_id and cfg.secret_access_key:
                        cred_kwargs["aws_access_key_id"] = SecretStr(cfg.access_key_id)
                        cred_kwargs["aws_secret_access_key"] = SecretStr(cfg.secret_access_key)
                        if cfg.session_token:
                            cred_kwargs["aws_session_token"] = SecretStr(cfg.session_token)

                    self._bedrock_client = create_aws_client(
                        service_name="bedrock-agent-runtime",
                        region_name=cfg.region,
                        **cred_kwargs,
                    )
        return self._bedrock_client

    def rerank(
        self,
        query: str,
        candidates: list[Document],
        *,
        k: int = 10,
        reranker_type: str = "bedrock_cohere",
        reranker_kwargs: dict[str, Any] | None = None,
    ) -> list[Document]:
        """Rerank candidate documents and return the top `k`.

        Falls back to `candidates[:k]` if the reranker call fails so search
        availability is preserved.

        Args:
            query: User search query used for relevance scoring.
            candidates: Candidate `Document` objects from initial retrieval.
            k: Maximum number of reranked documents to return.
            reranker_type: Reranker implementation key passed to `create_reranker`.
            reranker_kwargs: Optional overrides merged into the reranker config.

        Returns:
            Reranked list of up to `k` documents, or `candidates[:k]` on error.
        """
        if not candidates:
            logger.warning("No candidates found for reranking")
            return []

        try:
            merged_kwargs = self.build_bedrock_rerank_kwargs(top_n=k)
            merged_kwargs.update(reranker_kwargs or {})
            top_n = merged_kwargs.get("top_n")
            if isinstance(top_n, int) and not isinstance(top_n, bool):
                merged_kwargs["top_n"] = min(top_n, len(candidates))

            logger.debug("Reranking %d candidates to get top %s", len(candidates), merged_kwargs["top_n"])
            reranker = create_reranker(
                reranker_type=reranker_type,
                client=self.get_bedrock_client(),
                **merged_kwargs,
            )
            reranked = list(reranker.compress_documents(documents=candidates, query=query))
            logger.info("Reranking complete: %d -> %d results", len(candidates), len(reranked))
            return reranked
        except Exception as e:
            logger.error("Reranking failed: %s", e, exc_info=True)
            logger.warning("Falling back to top-k candidates without reranking")
            return candidates[:k]

    def close(self) -> None:
        """Drop cached rerank client references."""
        with self._lock:
            self._bedrock_client = None

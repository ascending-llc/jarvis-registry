"""Relevance score extraction for vector-indexed document models."""

from __future__ import annotations

import math
from typing import Any


def extract_relevance_score(metadata: dict[str, Any] | None) -> float | None:
    """Extract and clamp a relevance score from document metadata.

    Prefers `relevance_score` (from reranking) over `_score` (from vector/hybrid
    retrieval), rejects booleans and non-finite floats, clamps to `[0.0, 1.0]`,
    and rounds to 3 decimal places.

    Args:
        metadata: LangChain `Document.metadata` dictionary, or `None`.

    Returns:
        Normalized score in `[0.0, 1.0]`, or `None` when absent or invalid.
    """
    if not metadata:
        return None
    raw = metadata.get("relevance_score")
    if raw is None:
        raw = metadata.get("_score")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return round(max(0.0, min(1.0, value)), 3)

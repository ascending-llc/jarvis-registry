"""Batch operation result model."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class BatchResult:
    """Summary counts and error details for a bulk vector operation.

    Attributes:
        total: Total number of documents processed.
        successful: Number of documents written successfully.
        failed: Number of documents that failed.
        errors: Per-item error details recorded during the batch.
    """

    total: int
    successful: int
    failed: int
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        """Return the success percentage in `[0.0, 100.0]`."""
        if self.total == 0:
            return 0.0
        return (self.successful / self.total) * 100.0

    @property
    def has_errors(self) -> bool:
        """Return True when any error entries were recorded."""
        return len(self.errors) > 0

    def __str__(self) -> str:
        return f"BatchResult(total={self.total}, successful={self.successful}, failed={self.failed}, errors={len(self.errors)})"

    def __repr__(self) -> str:
        return self.__str__()

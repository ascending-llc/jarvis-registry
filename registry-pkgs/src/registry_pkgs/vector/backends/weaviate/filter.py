"""Weaviate v4 `FilterTranslator` implementation."""

from __future__ import annotations

from typing import Any

from weaviate.classes.query import Filter, FilterReturn

from ...core.filters import Comparison, CompoundFilter, FilterNode, RawFilter


class WeaviateFilterTranslator:
    """Translate `FilterNode` AST nodes into Weaviate v4 filter objects."""

    def is_native(self, filters: Any) -> bool:
        """Return True if `filters` is a native Weaviate filter instance."""
        return isinstance(filters, FilterReturn)

    def translate(self, node: FilterNode) -> FilterReturn:
        """Translate a validated `FilterNode` into a Weaviate v4 filter.

        Args:
            node: Parsed filter AST node (`Comparison`, `CompoundFilter`, or `RawFilter`).

        Returns:
            Equivalent Weaviate `FilterReturn` expression.

        Raises:
            ValueError: If the node type or comparison operator is unsupported.
        """
        if isinstance(node, RawFilter):
            return node.value
        if isinstance(node, Comparison):
            prop = Filter.by_property(node.field)
            if node.op == "eq":
                return prop.equal(node.value)
            if node.op == "ne":
                return prop.not_equal(node.value)
            if node.op == "gt":
                return prop.greater_than(node.value)
            if node.op == "gte":
                return prop.greater_or_equal(node.value)
            if node.op == "lt":
                return prop.less_than(node.value)
            if node.op == "lte":
                return prop.less_or_equal(node.value)
            if node.op == "in":
                return prop.contains_any(list(node.value))
            raise ValueError(f"Unsupported comparison operator for Weaviate: {node.op}")

        if isinstance(node, CompoundFilter):
            translated = [self.translate(child) for child in node.children]
            result = translated[0]
            for child in translated[1:]:
                result = (result & child) if node.op == "and" else (result | child)
            return result

        raise ValueError(f"Unsupported filter node: {type(node).__name__}")

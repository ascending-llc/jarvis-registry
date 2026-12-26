"""Backend-agnostic, fail-closed filter AST and parser."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .protocols import FilterTranslator

ComparisonOp = Literal["eq", "ne", "gt", "gte", "lt", "lte", "in"]
LogicalOp = Literal["and", "or"]

_OPERATOR_MAP: dict[str, ComparisonOp] = {
    "$eq": "eq",
    "$ne": "ne",
    "$gt": "gt",
    "$gte": "gte",
    "$lt": "lt",
    "$lte": "lte",
    "$in": "in",
}


@dataclass(frozen=True, slots=True)
class Comparison:
    """Leaf comparison predicate: `field <op> value`."""

    field: str
    op: ComparisonOp
    value: Any


@dataclass(frozen=True, slots=True)
class CompoundFilter:
    """Boolean combination (`and` / `or`) of child filter nodes."""

    op: LogicalOp
    children: tuple[FilterNode, ...]


@dataclass(frozen=True, slots=True)
class RawFilter:
    """Wrapper for a pre-built backend-native filter embedded inside a logical group."""

    value: Any


FilterNode = Comparison | CompoundFilter | RawFilter


def _combine(op: LogicalOp, nodes: list[FilterNode]) -> FilterNode:
    if len(nodes) == 1:
        return nodes[0]
    return CompoundFilter(op=op, children=tuple(nodes))


def _parse_field_condition(key: str, value: Any) -> FilterNode:
    if isinstance(value, dict):
        if not value:
            raise ValueError(f"Empty operator dict for filter key '{key}'")
        nodes: list[FilterNode] = []
        for raw_op, val in value.items():
            op = _OPERATOR_MAP.get(raw_op)
            if op is None:
                raise ValueError(f"Unsupported filter operator '{raw_op}' for key '{key}'")
            if op == "in":
                if not isinstance(val, list) or len(val) == 0:
                    raise ValueError(f"Filter operator '$in' for key '{key}' requires a non-empty list")
                nodes.append(
                    Comparison(field=key, op="eq", value=val[0])
                    if len(val) == 1
                    else Comparison(field=key, op="in", value=tuple(val))
                )
            else:
                nodes.append(Comparison(field=key, op=op, value=val))
        return _combine("and", nodes)

    if isinstance(value, list):
        if len(value) == 0:
            raise ValueError(f"Empty list for filter key '{key}' is not allowed")
        if len(value) == 1:
            return Comparison(field=key, op="eq", value=value[0])
        return Comparison(field=key, op="in", value=tuple(value))

    return Comparison(field=key, op="eq", value=value)


def parse_dict_filter(
    filters: dict[str, Any],
    *,
    is_native: Callable[[Any], bool] | None = None,
) -> FilterNode | None:
    """Parse a Mongo-style filter dict into a `FilterNode` AST.

    Supports `$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$and`, and `$or`.
    Rejects unsupported operators (including `$not`) and empty lists fail-closed.

    Args:
        filters: Filter dictionary using Mongo-style syntax.
        is_native: Optional predicate recognizing pre-built backend-native filters
            embedded inside `$and` / `$or` lists.

    Returns:
        Root `FilterNode` AST, or `None` if `filters` is empty.

    Raises:
        ValueError: If any operator, list value, or nested entry is invalid.
    """
    if not filters:
        return None

    nodes: list[FilterNode] = []

    logical_ops: tuple[tuple[str, LogicalOp], ...] = (("$and", "and"), ("$or", "or"))
    for logical_key, logical_op in logical_ops:
        if logical_key not in filters:
            continue
        raw_children = filters[logical_key]
        if not isinstance(raw_children, list) or len(raw_children) == 0:
            raise ValueError(f"Filter list for '{logical_key}' must be a non-empty list")
        parsed_children: list[FilterNode] = []
        for child in raw_children:
            if is_native is not None and is_native(child):
                parsed_children.append(RawFilter(value=child))
                continue
            if not isinstance(child, dict):
                raise ValueError(f"Entries inside '{logical_key}' must be filter dicts, got {type(child).__name__}")
            parsed = parse_dict_filter(child, is_native=is_native)
            if parsed is None:
                raise ValueError(f"Empty filter dict inside '{logical_key}' is not allowed")
            parsed_children.append(parsed)
        nodes.append(_combine(logical_op, parsed_children))

    if "$not" in filters:
        raise ValueError("Filter operator '$not' is not supported")

    for key, value in filters.items():
        if key in ("$and", "$or", "$not"):
            continue
        nodes.append(_parse_field_condition(key, value))

    if not nodes:
        return None
    return _combine("and", nodes)


def normalize_filter(filters: Any, translator: FilterTranslator) -> Any:
    """Normalize `None`, native filters, or dict DSL into a backend filter (fail-closed).

    Args:
        filters: `None`, an empty dict, a native backend filter, or a Mongo-style dict.
        translator: Backend `FilterTranslator` implementation.

    Returns:
        Translated backend-native filter, or `None` if `filters` is empty.

    Raises:
        ValueError: If `filters` has an unsupported type or invalid DSL syntax.
    """
    if filters is None:
        return None
    if translator.is_native(filters):
        return filters
    if isinstance(filters, dict):
        if not filters:
            return None
        ast = parse_dict_filter(filters, is_native=translator.is_native)
        if ast is None:
            return None
        return translator.translate(ast)
    raise ValueError(f"Unsupported filter type: {type(filters).__name__}")

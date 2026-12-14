"""Backfill ``metadata.endpointBinding`` on existing Registry MCP OAuth tokens.

AS-2080 binds every Registry MCP OAuth token to a versioned SHA-256 fingerprint of its
server's ``_id`` and endpoint configuration fields, and rejects tokens without a matching
fingerprint. Running this migration before or during rollout stamps existing users' tokens
so they are not all forced to log in again.

Scope: only Registry's own ``registry:mcp:*`` identifiers with the MCP OAuth access and
refresh token types (``mcp_oauth`` and ``mcp_oauth_refresh``). Jarvis Chat's ``mcp:*``
records in the shared ``tokens`` collection are never matched or modified.

Frozen algorithm: ``_ENDPOINT_FIELDS``, value normalization, and the ``v1`` fingerprint
calculation are copied rather than imported so this migration always produces the ``v1``
value it was written for, regardless of future runtime changes.

Idempotency & concurrency: both the read cursor and each batched ``UpdateOne`` filter on
``{"metadata.endpointBinding": {"$exists": False}}`` and merge into ``metadata`` using an
aggregation pipeline (safe when ``metadata`` is ``null`` or absent). Re-runs and partial
runs are safe, and bindings written concurrently by new pods are never overwritten.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

from pymongo import UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

# Copied, not imported: this migration must keep matching and producing the v1 values it was written for.
_ENDPOINT_BINDING_VERSION = "v1"
_ENDPOINT_FIELDS: tuple[tuple[str, ...], ...] = (
    ("url",),
    ("oauth", "authorization_url"),
    ("oauth", "token_url"),
    ("oauth", "issuer"),
    ("oauth", "resource"),
    ("oauth", "additional_params"),
)
_REGISTRY_IDENTIFIER_PREFIX = "registry:mcp:"
_REGISTRY_IDENTIFIER_PATTERN = "^registry:mcp:"
_REFRESH_SUFFIX = ":refresh"
_TOKEN_TYPES = ["mcp_oauth", "mcp_oauth_refresh"]
_BATCH_SIZE = 500


def _get_nested(config: Mapping[str, Any] | None, path: tuple[str, ...]) -> Any:
    current: Any = config
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _normalize_value(value: Any) -> Any:
    return value or None


def _compute_fingerprint(server_doc: Mapping[str, Any]) -> str:
    config = server_doc.get("config")
    payload = {
        "serverId": str(server_doc["_id"]),
        "fields": {".".join(path): _normalize_value(_get_nested(config, path)) for path in _ENDPOINT_FIELDS},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{_ENDPOINT_BINDING_VERSION}:{digest}"


def _extract_server_name(token_type: Any, identifier: Any) -> str | None:
    if not isinstance(identifier, str) or not identifier.startswith(_REGISTRY_IDENTIFIER_PREFIX):
        return None
    rest = identifier.removeprefix(_REGISTRY_IDENTIFIER_PREFIX)
    if token_type == "mcp_oauth":
        return rest or None
    if token_type == "mcp_oauth_refresh":
        if not rest.endswith(_REFRESH_SUFFIX):
            return None
        return rest.removesuffix(_REFRESH_SUFFIX) or None
    return None


async def up(db: AsyncDatabase) -> None:
    mcpservers = db["mcpservers"]
    tokens = db["tokens"]

    # 1. Load servers once and map unique serverName -> v1 fingerprint.
    fingerprints: dict[str, str] = {}
    ambiguous_names: set[str] = set()
    server_cursor = mcpservers.find(
        {},
        {"_id": 1, "serverName": 1, "config.url": 1, "config.oauth": 1},
    )
    async for server_doc in server_cursor:
        server_name = server_doc.get("serverName")
        if not isinstance(server_name, str) or not server_name:
            continue
        if server_name in ambiguous_names:
            continue
        if server_name in fingerprints:
            del fingerprints[server_name]
            ambiguous_names.add(server_name)
            continue
        fingerprints[server_name] = _compute_fingerprint(server_doc)

    # 2. Stream unbound Registry OAuth tokens and stamp in batches.
    token_filter = {
        "identifier": {"$regex": _REGISTRY_IDENTIFIER_PATTERN},
        "type": {"$in": _TOKEN_TYPES},
        "metadata.endpointBinding": {"$exists": False},
    }
    token_cursor = tokens.find(token_filter, {"_id": 1, "type": 1, "identifier": 1})

    stamped = 0
    orphaned = 0
    ambiguous = 0
    already_bound = 0
    ops: list[UpdateOne] = []

    async def _flush() -> None:
        nonlocal stamped, already_bound, ops
        if not ops:
            return
        batch = ops
        ops = []
        result = await tokens.bulk_write(batch, ordered=False)
        stamped += result.modified_count
        already_bound += len(batch) - result.matched_count
        await asyncio.sleep(0)

    async for token_doc in token_cursor:
        server_name = _extract_server_name(token_doc.get("type"), token_doc.get("identifier"))
        if server_name is None:
            orphaned += 1
            continue
        if server_name in ambiguous_names:
            ambiguous += 1
            continue
        fp = fingerprints.get(server_name)
        if fp is None:
            orphaned += 1
            continue

        ops.append(
            UpdateOne(
                {"_id": token_doc["_id"], "metadata.endpointBinding": {"$exists": False}},
                [
                    {
                        "$set": {
                            "metadata": {
                                "$mergeObjects": [
                                    {"$ifNull": ["$metadata", {}]},
                                    {"endpointBinding": fp},
                                ]
                            }
                        }
                    }
                ],
            )
        )
        if len(ops) >= _BATCH_SIZE:
            await _flush()

    await _flush()

    logger.info(
        "bound registry OAuth tokens to endpoints: stamped=%d orphaned=%d ambiguous=%d already_bound=%d",
        stamped,
        orphaned,
        ambiguous,
        already_bound,
    )

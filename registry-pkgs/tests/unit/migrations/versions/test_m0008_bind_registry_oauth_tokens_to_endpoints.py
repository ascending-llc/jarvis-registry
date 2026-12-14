"""Tests for migration 0008: bind Registry MCP OAuth tokens to server endpoints."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from registry_pkgs.migrations.versions import m0008_bind_registry_oauth_tokens_to_endpoints as migration
from registry_pkgs.models import TokenType
from registry_pkgs.oauth.endpoint_binding import endpoint_binding
from registry_pkgs.oauth.token_service import (
    registry_access_token_identifier,
    registry_refresh_token_identifier,
)


class _Cursor:
    def __init__(self, docs: list[dict]) -> None:
        self._docs = iter(docs)

    def __aiter__(self) -> "_Cursor":
        return self

    async def __anext__(self) -> dict:
        try:
            return next(self._docs)
        except StopIteration:
            raise StopAsyncIteration from None


def _make_db(servers: list[dict], tokens: list[dict]) -> tuple[MagicMock, MagicMock, MagicMock]:
    servers_col = MagicMock(find=MagicMock(return_value=_Cursor(servers)))

    async def _bulk_write(ops, *, ordered: bool = True):
        return MagicMock(matched_count=len(ops), modified_count=len(ops))

    tokens_col = MagicMock(
        find=MagicMock(return_value=_Cursor(tokens)),
        bulk_write=AsyncMock(side_effect=_bulk_write),
    )

    def _getitem(name: str) -> MagicMock:
        if name == "mcpservers":
            return servers_col
        if name == "tokens":
            return tokens_col
        raise KeyError(name)

    db = MagicMock()
    db.__getitem__ = MagicMock(side_effect=_getitem)
    return db, servers_col, tokens_col


@pytest.mark.asyncio
async def test_queries_mcpservers_once_and_filters_only_unbound_registry_tokens() -> None:
    db, servers_col, tokens_col = _make_db([], [])

    await migration.up(db)

    servers_col.find.assert_called_once_with(
        {},
        {"_id": 1, "serverName": 1, "config.url": 1, "config.oauth": 1},
    )
    tokens_col.find.assert_called_once()
    token_filter, projection = tokens_col.find.call_args.args
    assert token_filter["metadata.endpointBinding"] == {"$exists": False}
    assert sorted(token_filter["type"]["$in"]) == sorted(
        [TokenType.MCP_OAUTH_ACCESS.value, TokenType.MCP_OAUTH_REFRESH.value]
    )
    pattern = token_filter["identifier"]["$regex"]
    assert re.match(pattern, registry_access_token_identifier("atlassian"))
    assert re.match(pattern, registry_refresh_token_identifier("atlassian"))
    assert not re.match(pattern, "mcp:atlassian")  # Jarvis Chat's tokens
    assert not re.match(pattern, "mcp:atlassian:refresh")
    assert projection == {"_id": 1, "type": 1, "identifier": 1}
    tokens_col.bulk_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_stamps_access_refresh_and_null_metadata_and_parses_colon_names() -> None:
    server_id = ObjectId("65f000000000000000000010")
    colon_server_id = ObjectId("65f000000000000000000011")
    servers = [
        {"_id": server_id, "serverName": "atlassian", "config": {"url": "https://mcp.atlassian.com/v2/mcp"}},
        {"_id": colon_server_id, "serverName": "org:team:srv", "config": {"url": "https://org.example/mcp"}},
    ]
    t1, t2, t3, t4 = ObjectId(), ObjectId(), ObjectId(), ObjectId()
    tokens = [
        {"_id": t1, "type": "mcp_oauth", "identifier": "registry:mcp:atlassian", "metadata": {"clientId": "c1"}},
        {"_id": t2, "type": "mcp_oauth_refresh", "identifier": "registry:mcp:atlassian:refresh", "metadata": None},
        {"_id": t3, "type": "mcp_oauth", "identifier": "registry:mcp:org:team:srv"},
        {"_id": t4, "type": "mcp_oauth_refresh", "identifier": "registry:mcp:org:team:srv:refresh"},
    ]
    db, servers_col, tokens_col = _make_db(servers, tokens)

    await migration.up(db)

    assert servers_col.find.call_count == 1
    tokens_col.bulk_write.assert_awaited_once()
    ops = tokens_col.bulk_write.await_args.args[0]
    assert tokens_col.bulk_write.await_args.kwargs == {"ordered": False}
    assert len(ops) == 4

    fp_atlassian = migration._compute_fingerprint(servers[0])
    fp_colon = migration._compute_fingerprint(servers[1])
    expected_fp_by_id = {t1: fp_atlassian, t2: fp_atlassian, t3: fp_colon, t4: fp_colon}

    for op in ops:
        token_id = op._filter["_id"]
        assert op._filter == {"_id": token_id, "metadata.endpointBinding": {"$exists": False}}
        # Pipeline update handles metadata: null safely via $ifNull + $mergeObjects.
        assert op._doc == [
            {
                "$set": {
                    "metadata": {
                        "$mergeObjects": [
                            {"$ifNull": ["$metadata", {}]},
                            {"endpointBinding": expected_fp_by_id[token_id]},
                        ]
                    }
                }
            }
        ]


@pytest.mark.asyncio
async def test_skips_orphaned_and_ambiguous_server_names() -> None:
    servers = [
        {"_id": ObjectId(), "serverName": "dup", "config": {"url": "https://a.example/mcp"}},
        {"_id": ObjectId(), "serverName": "dup", "config": {"url": "https://b.example/mcp"}},
        {"_id": ObjectId(), "serverName": "unique", "config": {"url": "https://u.example/mcp"}},
    ]
    keep_id = ObjectId()
    tokens = [
        {"_id": ObjectId(), "type": "mcp_oauth", "identifier": "registry:mcp:ghost"},
        {"_id": ObjectId(), "type": "mcp_oauth_refresh", "identifier": "registry:mcp:ghost:refresh"},
        {"_id": ObjectId(), "type": "mcp_oauth", "identifier": "registry:mcp:dup"},
        {"_id": ObjectId(), "type": "mcp_oauth_refresh", "identifier": "registry:mcp:dup:refresh"},
        {"_id": keep_id, "type": "mcp_oauth", "identifier": "registry:mcp:unique"},
    ]
    db, _, tokens_col = _make_db(servers, tokens)

    await migration.up(db)

    tokens_col.bulk_write.assert_awaited_once()
    ops = tokens_col.bulk_write.await_args.args[0]
    assert [op._filter["_id"] for op in ops] == [keep_id]


@pytest.mark.asyncio
async def test_batches_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "_BATCH_SIZE", 2)
    servers = [{"_id": ObjectId(), "serverName": "srv", "config": {"url": "https://s.example/mcp"}}]
    tokens = [{"_id": ObjectId(), "type": "mcp_oauth", "identifier": "registry:mcp:srv"} for _ in range(5)]
    db, _, tokens_col = _make_db(servers, tokens)

    await migration.up(db)

    batch_sizes = [len(call.args[0]) for call in tokens_col.bulk_write.await_args_list]
    assert batch_sizes == [2, 2, 1]
    assert all(call.kwargs == {"ordered": False} for call in tokens_col.bulk_write.await_args_list)


@pytest.mark.asyncio
async def test_idempotent_rerun_stamps_nothing_second_time() -> None:
    server = {"_id": ObjectId(), "serverName": "srv", "config": {"url": "https://s.example/mcp"}}
    stored_tokens = [
        {"_id": ObjectId(), "type": "mcp_oauth", "identifier": "registry:mcp:srv", "metadata": None},
        {
            "_id": ObjectId(),
            "type": "mcp_oauth_refresh",
            "identifier": "registry:mcp:srv:refresh",
            "metadata": {"clientId": "c1"},
        },
        {
            "_id": ObjectId(),
            "type": "mcp_oauth",
            "identifier": "registry:mcp:srv",
            "metadata": {"endpointBinding": "v1:existing"},
        },
    ]

    def _find_tokens(filter_: dict, projection: dict) -> _Cursor:
        # Simulate MongoDB filter on metadata.endpointBinding $exists: False.
        assert filter_["metadata.endpointBinding"] == {"$exists": False}
        unbound = [
            doc
            for doc in stored_tokens
            if not (isinstance(doc.get("metadata"), dict) and "endpointBinding" in doc["metadata"])
        ]
        return _Cursor(unbound)

    async def _apply_bulk(ops, *, ordered: bool = False):
        modified = 0
        for op in ops:
            doc = next(d for d in stored_tokens if d["_id"] == op._filter["_id"])
            if isinstance(doc.get("metadata"), dict) and "endpointBinding" in doc["metadata"]:
                continue
            fp = op._doc[0]["$set"]["metadata"]["$mergeObjects"][1]["endpointBinding"]
            doc["metadata"] = {**(doc.get("metadata") or {}), "endpointBinding": fp}
            modified += 1
        return MagicMock(matched_count=modified, modified_count=modified)

    servers_col = MagicMock(find=MagicMock(side_effect=lambda *a, **kw: _Cursor([server])))
    tokens_col = MagicMock(
        find=MagicMock(side_effect=_find_tokens),
        bulk_write=AsyncMock(side_effect=_apply_bulk),
    )
    db = MagicMock()
    db.__getitem__ = MagicMock(side_effect=lambda name: servers_col if name == "mcpservers" else tokens_col)

    await migration.up(db)
    assert tokens_col.bulk_write.await_count == 1
    expected_fp = migration._compute_fingerprint(server)
    assert stored_tokens[0]["metadata"] == {"endpointBinding": expected_fp}
    assert stored_tokens[1]["metadata"] == {"clientId": "c1", "endpointBinding": expected_fp}
    assert stored_tokens[2]["metadata"] == {"endpointBinding": "v1:existing"}

    # Second run finds nothing to stamp.
    await migration.up(db)
    assert tokens_col.bulk_write.await_count == 1


@pytest.mark.parametrize(
    "server_doc",
    [
        {"_id": ObjectId("65f000000000000000000001"), "config": {}},
        {"_id": ObjectId("65f000000000000000000002"), "config": {"url": "https://a.example/mcp"}},
        {
            "_id": ObjectId("65f000000000000000000003"),
            "config": {
                "url": "https://mcp.example.com/v1",
                "oauth": {
                    "authorization_url": "https://auth.example.com/authorize",
                    "token_url": "https://auth.example.com/token",
                    "issuer": "https://auth.example.com",
                    "resource": "https://mcp.example.com/v1",
                    "additional_params": {"b": "2", "a": "1"},
                    "client_id": "ignored-client",
                },
            },
        },
        {
            "_id": ObjectId("65f000000000000000000004"),
            "config": {"url": "", "oauth": {"token_url": None, "additional_params": {}}},
        },
    ],
)
def test_copied_fingerprint_matches_runtime_endpoint_binding(server_doc: dict) -> None:
    server = SimpleNamespace(id=server_doc["_id"], config=server_doc["config"])
    assert migration._compute_fingerprint(server_doc) == endpoint_binding(server)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_logs_already_bound_count_on_concurrent_stamp(caplog: pytest.LogCaptureFixture) -> None:
    servers = [{"_id": ObjectId(), "serverName": "srv", "config": {"url": "https://s.example/mcp"}}]
    tokens = [{"_id": ObjectId(), "type": "mcp_oauth", "identifier": "registry:mcp:srv"} for _ in range(3)]
    servers_col = MagicMock(find=MagicMock(return_value=_Cursor(servers)))
    # Simulate 2 of 3 tokens concurrently stamped by a new pod before bulk_write ran.
    tokens_col = MagicMock(
        find=MagicMock(return_value=_Cursor(tokens)),
        bulk_write=AsyncMock(return_value=MagicMock(matched_count=1, modified_count=1)),
    )
    db = MagicMock()
    db.__getitem__ = MagicMock(side_effect=lambda name: servers_col if name == "mcpservers" else tokens_col)

    with caplog.at_level("INFO"):
        await migration.up(db)

    assert "stamped=1 orphaned=0 ambiguous=0 already_bound=2" in caplog.text

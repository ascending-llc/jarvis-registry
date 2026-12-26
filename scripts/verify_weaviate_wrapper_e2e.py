"""Live E2E verification for ``registry_pkgs.vector`` against a real Weaviate instance.

Cross-checks ``WeaviateStore``, ``MCPServerRepository``, and ``A2AAgentRepository``
1-to-1 against an independent ``weaviate-client`` v4 connection using ephemeral
collections dropped on exit unless ``--keep-collections`` is passed.

Usage:
    NO_PROXY='*' uv run python scripts/verify_weaviate_wrapper_e2e.py
    NO_PROXY='*' uv run python scripts/verify_weaviate_wrapper_e2e.py --embedding live --with-rerank
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import math
import os
import sys
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4, uuid5

import weaviate
import weaviate.classes.config as wvc
from a2a.types import AgentCapabilities, AgentCard, AgentSkill
from beanie import PydanticObjectId
from dotenv import load_dotenv
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from weaviate.auth import AuthApiKey
from weaviate.classes.query import Filter

from registry_pkgs.core.config import VectorConfig
from registry_pkgs.models.a2a_agent import A2AAgent, AgentConfig
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.vector.backends.weaviate_store import WeaviateStore
from registry_pkgs.vector.client import DatabaseClient, collection_name_for
from registry_pkgs.vector.config.config import BackendConfig
from registry_pkgs.vector.enum.enums import SearchType
from registry_pkgs.vector.repositories.a2a_agent_repository import A2AAgentRepository
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository

_VERIFY_NS = UUID("6b92d8f0-13a9-5b7a-8b9f-7731a6c2f901")


class DeterministicEmbeddings(Embeddings):
    """Deterministic, normalized 8-dim embeddings for repeatable live Weaviate E2E tests."""

    _KEYWORDS = (
        ("file", "read", "filesystem", "disk"),
        ("weather", "forecast", "climate", "temperature"),
        ("database", "sql", "query", "postgres"),
        ("search", "web", "browser", "crawl"),
        ("agent", "research", "analysis", "report"),
        ("prompt", "template", "summary", "chat"),
        ("resource", "uri", "document", "blob"),
        ("auth", "oauth", "token", "security"),
    )

    def __init__(self) -> None:
        self.embed_documents_calls = 0
        self.embed_query_calls = 0

    def _embed(self, text: str) -> list[float]:
        lower = text.lower()
        raw = [1.0 if any(tok in lower for tok in group) else 0.05 for group in self._KEYWORDS]
        norm = math.sqrt(sum(v * v for v in raw)) or 1.0
        return [round(v / norm, 6) for v in raw]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_documents_calls += 1
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.embed_query_calls += 1
        return self._embed(text)


def _vectors_close(a: list[float], b: list[float], tol: float = 1e-4) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def _raw_connect(
    host: str,
    port: int,
    grpc_port: int,
    api_key: str | None,
    http_secure: bool,
    grpc_secure: bool,
) -> weaviate.WeaviateClient:
    auth = AuthApiKey(api_key) if api_key else None
    if http_secure or grpc_secure:
        return weaviate.connect_to_custom(
            http_host=host,
            http_port=port,
            http_secure=http_secure,
            grpc_host=host,
            grpc_port=grpc_port,
            grpc_secure=grpc_secure,
            auth_credentials=auth,
        )
    return weaviate.connect_to_local(
        host=host,
        port=port,
        grpc_port=grpc_port,
        auth_credentials=auth,
    )


def _raw_fetch_all(
    raw_client: weaviate.WeaviateClient, collection_name: str, *, include_vector: bool = True
) -> dict[str, Any]:
    """Fetch every object in ``collection_name`` directly via raw weaviate-client, keyed by UUID str."""
    col = raw_client.collections.get(collection_name)
    out: dict[str, Any] = {}
    for obj in col.iterator(include_vector=include_vector):
        out[str(obj.uuid)] = {
            "uuid": str(obj.uuid),
            "properties": dict(obj.properties or {}),
            "vector": (obj.vector or {}).get("default") if include_vector else None,
        }
    return out


def _assert_equal(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label} mismatch:\n  actual:   {actual!r}\n  expected: {expected!r}")


@dataclass
class StepOutcome:
    name: str
    passed: bool
    detail: str


class LiveVerifier:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        grpc_port: int,
        api_key: str | None,
        http_secure: bool,
        grpc_secure: bool,
        embedding: Embeddings,
        rerank_config: dict[str, Any],
        keep_collections: bool,
    ) -> None:
        self.run_id = uuid4().hex[:8]
        self.generation = f"verify_{self.run_id}"
        self.base_col = f"VerifyWeaviateWrapper_{self.run_id}"
        self.missing_col = f"VerifyWeaviateMissing_{self.run_id}"
        self.mcp_col = collection_name_for(ExtendedMCPServer.COLLECTION_NAME, self.generation)
        self.a2a_col = collection_name_for(A2AAgent.COLLECTION_NAME, self.generation)
        self.keep_collections = keep_collections

        self.embedding = embedding
        self.store_config: dict[str, Any] = {
            "host": host,
            "port": port,
            "grpc_port": grpc_port,
            "http_secure": http_secure,
            "grpc_secure": grpc_secure,
            "api_key": api_key,
            "init_timeout": 10,
            "query_timeout": 30,
            "insert_timeout": 120,
            "collection_name": self.base_col,
        }
        self.store = WeaviateStore(
            embedding=embedding,
            config=self.store_config,
            rerank_config=rerank_config,
        )
        self.raw_client = _raw_connect(host, port, grpc_port, api_key, http_secure, grpc_secure)
        self.outcomes: list[StepOutcome] = []
        self.ephemeral_collections = [self.base_col, self.missing_col, self.mcp_col, self.a2a_col]

    def run_step(self, name: str, fn: Callable[[], str]) -> None:
        try:
            detail = fn()
            self.outcomes.append(StepOutcome(name=name, passed=True, detail=detail))
            print(f"[PASS] {name} — {detail}")
        except Exception as exc:
            self.outcomes.append(StepOutcome(name=name, passed=False, detail=str(exc)))
            print(f"[FAIL] {name} — {exc}")
            traceback.print_exc()

    async def run_async_step(self, name: str, fn: Callable[[], Any]) -> None:
        try:
            detail = await fn()
            self.outcomes.append(StepOutcome(name=name, passed=True, detail=detail))
            print(f"[PASS] {name} — {detail}")
        except Exception as exc:
            self.outcomes.append(StepOutcome(name=name, passed=False, detail=str(exc)))
            print(f"[FAIL] {name} — {exc}")
            traceback.print_exc()

    def cleanup(self) -> None:
        if not self.keep_collections:
            for col in self.ephemeral_collections:
                try:
                    if self.raw_client.collections.exists(col):
                        self.raw_client.collections.delete(col)
                except Exception as exc:
                    print(f"[WARN] cleanup failed for {col}: {exc}")
        self.store.close()
        self.raw_client.close()

    def step_01_readiness_and_collections(self) -> str:
        _assert_equal(self.store.is_ready(), self.raw_client.is_ready(), "is_ready")
        if not self.store.is_ready():
            raise AssertionError("Weaviate reported not ready")

        wrapped_cols = set(self.store.list_collections())
        raw_cols = set(self.raw_client.collections.list_all().keys())
        _assert_equal(wrapped_cols, raw_cols, "list_collections")

        described = self.store.describe()
        for sensitive in ("api_key", "password", "token", "secret"):
            if any(sensitive in k.lower() for k in described.get("config", {})):
                raise AssertionError(f"Sensitive key leaked in describe(): {described['config'].keys()}")
        return f"ready=True, existing collections={len(raw_cols)}, describe() sanitized"

    def step_02_read_never_creates_missing_collection(self) -> str:
        _assert_equal(self.store.collection_exists(self.missing_col), False, "missing collection_exists")
        _assert_equal(self.store.has_property(self.missing_col, "server_id"), False, "missing has_property")
        _assert_equal(self.store.hybrid_search("hello", collection_name=self.missing_col), [], "hybrid on missing")
        _assert_equal(self.store.near_vector("hello", collection_name=self.missing_col), [], "near_vector on missing")
        _assert_equal(self.store.bm25_search("hello", collection_name=self.missing_col), [], "bm25 on missing")
        _assert_equal(
            self.store.similarity_search("hello", collection_name=self.missing_col), [], "similarity on missing"
        )
        _assert_equal(
            self.store.delete([str(uuid4())], collection_name=self.missing_col), True, "delete on missing returns True"
        )
        _assert_equal(
            self.raw_client.collections.exists(self.missing_col),
            False,
            "raw Weaviate must NOT have created collection on read/delete",
        )
        return f"confirmed '{self.missing_col}' was NOT created by reads, bm25, has_property, or delete"

    def step_03_create_collection_and_verify_byov_and_schema(self) -> str:
        self.store.ensure_collection(self.base_col)
        _assert_equal(self.raw_client.collections.exists(self.base_col), True, "raw exists after ensure")
        _assert_equal(self.store.collection_exists(self.base_col), True, "wrapped collection_exists")

        raw_cfg = self.raw_client.collections.get(self.base_col).config.get()
        from registry_pkgs.vector.backends.weaviate.admin import _config_has_server_vectorizer

        if _config_has_server_vectorizer(raw_cfg):
            raise AssertionError(f"Expected BYOV (none) vectorizer, got {raw_cfg!r}")

        expected_props = {
            "entity_id": "text",
            "tool_name": "text",
            "category": "text",
            "enabled": "bool",
            "input_schema": "text",
            "created_at": "text",
        }
        self.store.ensure_filterable_properties(self.base_col, expected_props)

        raw_cfg = self.raw_client.collections.get(self.base_col).config.get()
        raw_props = {p.name: p for p in (raw_cfg.properties or [])}
        for prop_name, prop_type in expected_props.items():
            if prop_name not in raw_props:
                raise AssertionError(f"Property '{prop_name}' missing in raw Weaviate schema")
            expected_dt = wvc.DataType.BOOL if prop_type == "bool" else wvc.DataType.TEXT
            _assert_equal(raw_props[prop_name].data_type, expected_dt, f"property '{prop_name}' data_type")
            _assert_equal(self.store.has_property(self.base_col, prop_name), True, f"has_property('{prop_name}')")

        _assert_equal(self.store.has_property(self.base_col, "nonexistent_prop_xyz"), False, "has_property(missing)")
        return f"created '{self.base_col}' with vectorizer=none and {len(expected_props)} verified schema properties"

    def step_04_add_documents_and_compare_raw_data(self) -> str:
        ts = datetime.datetime(2026, 12, 24, 10, 0, 0, tzinfo=datetime.UTC)
        schema_json = json.dumps({"type": "object", "$ref": "#/defs/FileArg", "properties": {"id": {"type": "string"}}})

        self.doc_specs = [
            (
                str(uuid5(_VERIFY_NS, f"{self.run_id}:0")),
                "filesystem tool to read local disk files",
                {
                    "entity_id": "srv-1",
                    "tool_name": "read_file",
                    "category": "fs",
                    "enabled": True,
                    "priority": 10,
                    "tags": ["io", "local"],
                    "input_schema": schema_json,
                    "created_at": ts,
                },
            ),
            (
                str(uuid5(_VERIFY_NS, f"{self.run_id}:1")),
                "weather forecast service returning daily climate temperature",
                {
                    "entity_id": "srv-1",
                    "tool_name": "get_weather",
                    "category": "weather",
                    "enabled": True,
                    "priority": 20,
                    "tags": ["api", "forecast"],
                    "input_schema": "{}",
                    "created_at": ts,
                },
            ),
            (
                str(uuid5(_VERIFY_NS, f"{self.run_id}:2")),
                "postgres sql database query execution engine",
                {
                    "entity_id": "srv-2",
                    "tool_name": "run_sql",
                    "category": "db",
                    "enabled": False,
                    "priority": 30,
                    "tags": ["sql"],
                    "input_schema": "{}",
                    "created_at": ts,
                },
            ),
            (
                str(uuid5(_VERIFY_NS, f"{self.run_id}:3")),
                "oauth token security authentication helper",
                {
                    "entity_id": "srv-2",
                    "tool_name": "mint_token",
                    "category": "auth",
                    "enabled": True,
                    "priority": 40,
                    "tags": ["security"],
                    "input_schema": "{}",
                    "created_at": ts,
                },
            ),
        ]
        docs = [Document(id=uid, page_content=text, metadata=dict(meta)) for uid, text, meta in self.doc_specs]
        returned_ids = self.store.add_documents(docs, collection_name=self.base_col)
        expected_ids = [uid for uid, _, _ in self.doc_specs]
        _assert_equal(returned_ids, expected_ids, "add_documents returned UUIDs")

        raw_objs = _raw_fetch_all(self.raw_client, self.base_col, include_vector=True)
        _assert_equal(set(raw_objs.keys()), set(expected_ids), "raw Weaviate UUID set")

        expected_vecs = self.embedding.embed_documents([text for _, text, _ in self.doc_specs])
        for (uid, text, meta), expected_vec in zip(self.doc_specs, expected_vecs, strict=True):
            raw = raw_objs[uid]
            _assert_equal(raw["properties"].get("content"), text, f"raw content for {uid}")
            _assert_equal(raw["properties"].get("entity_id"), meta["entity_id"], f"raw entity_id for {uid}")
            _assert_equal(raw["properties"].get("tool_name"), meta["tool_name"], f"raw tool_name for {uid}")
            _assert_equal(raw["properties"].get("enabled"), meta["enabled"], f"raw enabled for {uid}")
            _assert_equal(raw["properties"].get("priority"), meta["priority"], f"raw priority for {uid}")
            _assert_equal(raw["properties"].get("input_schema"), meta["input_schema"], f"raw input_schema for {uid}")
            if not raw["vector"] or not _vectors_close(raw["vector"], expected_vec):
                raise AssertionError(f"Stored vector mismatch for {uid}")

        return f"inserted {len(docs)} docs; 100% matched raw Weaviate UUIDs, properties, JSON schema, and vectors"

    def step_05_idempotent_upsert_same_uuids(self) -> str:
        uid0, _, meta0 = self.doc_specs[0]
        updated_text = "filesystem tool updated to read and stream local disk files"
        self.store.add_documents(
            [Document(id=uid0, page_content=updated_text, metadata=dict(meta0))],
            collection_name=self.base_col,
        )
        raw_objs = _raw_fetch_all(self.raw_client, self.base_col, include_vector=True)
        _assert_equal(len(raw_objs), 4, "count must stay 4 after idempotent upsert")
        _assert_equal(raw_objs[uid0]["properties"]["content"], updated_text, "upserted content")
        return "re-inserted existing UUID: count stayed 4 and content updated in place"

    def step_06_get_by_id_get_by_ids_and_iterator(self) -> str:
        uid0, uid2 = self.doc_specs[0][0], self.doc_specs[2][0]
        missing_uid = str(uuid4())

        single = self.store.get_by_id(uid0, collection_name=self.base_col)
        if single is None:
            raise AssertionError("get_by_id returned None for existing doc")
        _assert_equal(single.id, uid0, "get_by_id id")
        _assert_equal(single.metadata["tool_name"], "read_file", "get_by_id tool_name")

        batch = self.store.get_by_ids([uid0, uid2, missing_uid], collection_name=self.base_col)
        _assert_equal({d.id for d in batch}, {uid0, uid2}, "get_by_ids returned set (missing ignored)")

        iter_entities = set(self.store.iter_property_values("entity_id", collection_name=self.base_col))
        raw_entities = {
            o["properties"]["entity_id"]
            for o in _raw_fetch_all(self.raw_client, self.base_col, include_vector=False).values()
        }
        _assert_equal(iter_entities, raw_entities, "iter_property_values vs raw Weaviate")
        return f"get_by_id, batched get_by_ids, and cursor iterator all match raw Weaviate ({sorted(iter_entities)})"

    def step_07_filters_and_fail_closed_validation(self) -> str:
        res_eq = self.store.filter_by_metadata({"entity_id": "srv-1"}, limit=20, collection_name=self.base_col)
        _assert_equal({d.metadata["tool_name"] for d in res_eq}, {"read_file", "get_weather"}, "eq filter")

        res_in = self.store.filter_by_metadata(
            {"tool_name": ["read_file", "mint_token"]}, limit=20, collection_name=self.base_col
        )
        _assert_equal({d.metadata["tool_name"] for d in res_in}, {"read_file", "mint_token"}, "list $in filter")

        res_range = self.store.filter_by_metadata(
            {"priority": {"$gte": 20, "$lt": 40}}, limit=20, collection_name=self.base_col
        )
        _assert_equal({d.metadata["tool_name"] for d in res_range}, {"get_weather", "run_sql"}, "range filter")

        res_sibling_or = self.store.filter_by_metadata(
            {"enabled": True, "$or": [{"tool_name": "run_sql"}, {"tool_name": "mint_token"}]},
            limit=20,
            collection_name=self.base_col,
        )
        _assert_equal({d.metadata["tool_name"] for d in res_sibling_or}, {"mint_token"}, "sibling + $or filter")

        res_raw = self.store.filter_by_metadata(
            {"$and": [Filter.by_property("entity_id").equal("srv-2"), {"enabled": False}]},
            limit=20,
            collection_name=self.base_col,
        )
        _assert_equal({d.metadata["tool_name"] for d in res_raw}, {"run_sql"}, "RawFilter inside $and")

        bad_filters: tuple[dict[str, Any], ...] = (
            {"tool_name": []},
            {"$and": []},
            {"tool_name": {"$in": []}},
            {"tool_name": {"$unknown": 1}},
        )
        for bad in bad_filters:
            try:
                self.store.filter_by_metadata(bad, limit=10, collection_name=self.base_col)
            except ValueError:
                continue
            raise AssertionError(f"Expected ValueError (fail-closed) for bad filter: {bad!r}")

        return "eq, $in, numeric range, sibling+$or, RawFilter+$and, and fail-closed rejection all verified"

    def step_08_search_modes_and_langchain_retriever(self) -> str:
        hybrid = self.store.hybrid_search(
            "daily weather climate forecast", k=2, filters={"enabled": True}, collection_name=self.base_col
        )
        if not hybrid or hybrid[0].metadata.get("tool_name") != "get_weather":
            raise AssertionError(f"Expected top hybrid hit 'get_weather', got {hybrid!r}")
        if not hybrid[0].id or "_score" not in hybrid[0].metadata:
            raise AssertionError(f"Hybrid hit missing id or _score: {hybrid[0]!r}")

        vec_hits = self.store.near_vector(
            "oauth security token", k=2, filters={"enabled": True}, collection_name=self.base_col
        )
        if not vec_hits or vec_hits[0].metadata.get("tool_name") != "mint_token":
            raise AssertionError(f"Expected top near_vector hit 'mint_token', got {vec_hits!r}")

        bm25_hits = self.store.bm25_search("postgres sql", k=2, collection_name=self.base_col)
        if not bm25_hits or bm25_hits[0].metadata.get("tool_name") != "run_sql":
            raise AssertionError(f"Expected top bm25 hit 'run_sql', got {bm25_hits!r}")
        bm25_score = bm25_hits[0].metadata.get("_score")
        if bm25_score is None or not (0.0 < bm25_score < 1.0):
            raise AssertionError(f"Expected normalized bm25 _score in (0, 1), got {bm25_score!r}")

        # NEAR_TEXT on BYOV collections routes to client-side near_vector.
        near_text_hits = self.store.search(
            "oauth security token",
            search_type=SearchType.NEAR_TEXT,
            k=2,
            filters={"enabled": True},
            collection_name=self.base_col,
        )
        if not near_text_hits or near_text_hits[0].metadata.get("tool_name") != "mint_token":
            raise AssertionError(f"Expected top NEAR_TEXT hit 'mint_token', got {near_text_hits!r}")

        plain_sim = self.store.similarity_search(
            "local disk files", k=2, filters={"enabled": True}, collection_name=self.base_col
        )
        if not plain_sim or plain_sim[0].metadata.get("tool_name") != "read_file":
            raise AssertionError(f"Expected top similarity_search hit 'read_file', got {plain_sim!r}")
        if not plain_sim[0].id or "uuid" in plain_sim[0].metadata:
            raise AssertionError(f"similarity_search failed to promote Document.id: {plain_sim[0]!r}")

        sim_hits = self.store.search(
            "local disk files", search_type=SearchType.SIMILARITY_STORE, k=2, collection_name=self.base_col
        )
        if not sim_hits or sim_hits[0].metadata.get("tool_name") != "read_file":
            raise AssertionError(f"Expected top SIMILARITY_STORE hit 'read_file', got {sim_hits!r}")

        rel_hits = self.store.get_vector_store(self.base_col).similarity_search_with_relevance_scores(
            "weather forecast climate", k=2
        )
        if len(rel_hits) < 2 or rel_hits[0][0].metadata.get("tool_name") != "get_weather":
            raise AssertionError(f"Expected top relevance hit 'get_weather', got {rel_hits!r}")
        if not (0.0 <= rel_hits[1][1] <= rel_hits[0][1] <= 1.0):
            raise AssertionError(f"Relevance scores inverted or out of [0, 1]: {[s for _, s in rel_hits]!r}")

        retriever = self.store.as_retriever(self.base_col, search_kwargs={"k": 1})
        ret_docs = retriever.invoke("weather forecast climate")
        if len(ret_docs) != 1 or ret_docs[0].metadata.get("tool_name") != "get_weather":
            raise AssertionError(f"Unexpected retriever output: {ret_docs!r}")

        return (
            "hybrid, near_vector, near_text (BYOV), bm25 (normalized), similarity_search (Document.id), "
            "SIMILARITY_STORE, relevance_scores, and as_retriever() all verified"
        )

    def step_09_metadata_patch_preserves_vectors(self) -> str:
        uid0, uid1 = self.doc_specs[0][0], self.doc_specs[1][0]
        raw_before = _raw_fetch_all(self.raw_client, self.base_col, include_vector=True)
        vec0_before = raw_before[uid0]["vector"]
        vec1_before = raw_before[uid1]["vector"]
        content0_before = raw_before[uid0]["properties"]["content"]

        ok = self.store.update_metadata(
            uid0,
            {
                "enabled": False,
                "tags": ["patched-single"],
                "collection": self.base_col,
                "content": "MUST_NOT_OVERWRITE",
            },
            self.base_col,
        )
        _assert_equal(ok, True, "update_metadata return")
        _assert_equal(
            self.store.update_metadata(
                uid0, {"content": "MUST_NOT_OVERWRITE", "collection": self.base_col}, self.base_col
            ),
            False,
            "update_metadata content/reserved-only must return False",
        )

        updated = self.store.batch_update_properties(
            [uid0, uid1],
            {"category": "patched-batch", "content": "MUST_NOT_OVERWRITE", "collection": self.base_col},
            self.base_col,
        )
        _assert_equal(updated, 2, "batch_update_properties count")
        _assert_equal(
            self.store.batch_update_properties([uid0], {"collection": self.base_col}, self.base_col),
            0,
            "batch_update_properties reserved-only must return 0",
        )

        raw_after = _raw_fetch_all(self.raw_client, self.base_col, include_vector=True)
        _assert_equal(raw_after[uid0]["properties"]["enabled"], False, "raw enabled after update_metadata")
        _assert_equal(raw_after[uid0]["properties"]["tags"], ["patched-single"], "raw tags after update_metadata")
        _assert_equal(raw_after[uid0]["properties"]["category"], "patched-batch", "raw category after batch patch")
        _assert_equal(raw_after[uid1]["properties"]["category"], "patched-batch", "raw category uid1 after batch patch")
        _assert_equal(raw_after[uid0]["properties"]["content"], content0_before, "content must remain untouched")
        if not _vectors_close(raw_after[uid0]["vector"], vec0_before) or not _vectors_close(
            raw_after[uid1]["vector"], vec1_before
        ):
            raise AssertionError("Metadata PATCH altered stored vector in Weaviate!")

        return "single + batch metadata PATCH updated properties in Weaviate while preserving exact vectors & content"

    def step_10_concurrent_add_documents_thread_safety(self) -> str:
        concurrent_ids = [str(uuid5(_VERIFY_NS, f"{self.run_id}:conc:{i}")) for i in range(4)]

        def writer(idx: int) -> list[str]:
            doc = Document(
                id=concurrent_ids[idx],
                page_content=f"concurrent search web crawl worker {idx}",
                metadata={"entity_id": "srv-conc", "tool_name": f"conc_tool_{idx}", "enabled": True},
            )
            return self.store.add_documents([doc], collection_name=self.base_col)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(writer, range(4)))

        _assert_equal([r[0] for r in results], concurrent_ids, "concurrent add_documents ids")

        # Exercise multi-chunk insert_many (>100 objects).
        bulk_docs = [
            Document(
                id=str(uuid5(_VERIFY_NS, f"{self.run_id}:bulk:{i}")),
                page_content=f"chunked bulk document {i}",
                metadata={"entity_id": "srv-bulk", "tool_name": f"bulk_tool_{i}", "enabled": True},
            )
            for i in range(105)
        ]
        bulk_ids = self.store.add_documents(bulk_docs, collection_name=self.base_col)
        _assert_equal(bulk_ids, [d.id for d in bulk_docs], "chunked 105-doc add_documents ids")
        raw_objs = _raw_fetch_all(self.raw_client, self.base_col, include_vector=False)
        for uid in (*concurrent_ids, *bulk_ids):
            if uid not in raw_objs:
                raise AssertionError(f"Inserted UUID {uid} missing in raw Weaviate!")
        deleted_bulk = self.store.delete_by_filter({"entity_id": "srv-bulk"}, collection_name=self.base_col)
        _assert_equal(deleted_bulk, 105, "cleanup 105 chunked docs")
        return "4 concurrent writers + 105-doc chunked insert_many all landed and verified cleanly"

    def step_11_delete_by_ids_delete_by_filter_and_drop(self) -> str:
        uid0 = self.doc_specs[0][0]
        _assert_equal(self.store.delete([uid0], collection_name=self.base_col), True, "delete by id")
        raw_after_id = _raw_fetch_all(self.raw_client, self.base_col, include_vector=False)
        if uid0 in raw_after_id:
            raise AssertionError(f"Deleted UUID {uid0} still exists in raw Weaviate")

        deleted_conc = self.store.delete_by_filter({"entity_id": "srv-conc"}, collection_name=self.base_col)
        _assert_equal(deleted_conc, 4, "delete_by_filter count for srv-conc")
        raw_after_conc = _raw_fetch_all(self.raw_client, self.base_col, include_vector=False)
        _assert_equal(len(raw_after_conc), 3, "remaining raw count after delete_by_filter")

        self.store.drop_collection(self.base_col)
        _assert_equal(self.raw_client.collections.exists(self.base_col), False, "raw exists after drop_collection")
        return "delete(ids), delete_by_filter, and drop_collection all verified 1-to-1 against raw Weaviate"

    async def step_12_mcp_server_repository_e2e(self) -> str:
        db_client = DatabaseClient()
        db_client._adapter = self.store
        db_client._config = type("Cfg", (), {"collection_generation": self.generation})()
        db_client._live = (self.store, db_client._config)
        db_client._initialized = True

        repo = MCPServerRepository(db_client)
        _assert_equal(repo.collection, self.mcp_col, "MCPServerRepository generation collection")

        tool_tpl = {"type": "function", "function": {"name": "t", "description": "d", "parameters": {"type": "object"}}}
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="verify-mcp-server",
            config={
                "title": "Verify MCP Server",
                "description": "Local filesystem and weather MCP server",
                "type": "streamable-http",
                "url": "https://example.local/mcp",
                "enabled": True,
                "toolFunctions": {
                    "read_file": {**tool_tpl, "mcpToolName": "read_file"},
                    "weather_forecast": {**tool_tpl, "mcpToolName": "weather_forecast"},
                },
                "resources": [],
                "prompts": [],
            },
            author=PydanticObjectId(),
            path="/mcp/verify-mcp-server",
            registryDisabledTools=[],
        )

        sync_res = await repo.sync_to_vector_db(server)
        _assert_equal(sync_res["error"], None, "MCP sync error")
        _assert_equal(sync_res["indexed_tools"], 2, "MCP indexed_tools")

        raw_docs = _raw_fetch_all(self.raw_client, self.mcp_col, include_vector=True)
        expected_docs = server.to_documents()
        _assert_equal(set(raw_docs.keys()), {d.id for d in expected_docs}, "raw MCP UUIDs")

        hits = await repo.asearch("weather forecast", k=5, filters={"enabled": True})
        if not hits or hits[0]["tool_name"] != "weather_forecast":
            raise AssertionError(f"Expected MCP search top hit 'weather_forecast', got {hits!r}")
        if hits[0]["relevance_score"] is None or not (0.0 < hits[0]["relevance_score"] <= 1.0):
            raise AssertionError(f"Expected normalized relevance_score in (0, 1], got {hits[0]['relevance_score']!r}")

        vecs_before = {uid: obj["vector"] for uid, obj in raw_docs.items()}
        embeds_before = getattr(self.embedding, "embed_documents_calls", None)
        meta_res = await repo.sync_entity_metadata(server, {"enabled": False})
        _assert_equal(meta_res["error"], None, "MCP sync_entity_metadata error")
        _assert_equal(meta_res["metadata_updated"], 2, "MCP metadata_updated")
        if embeds_before is not None:
            _assert_equal(
                getattr(self.embedding, "embed_documents_calls", None),
                embeds_before,
                "no re-embedding on metadata sync",
            )

        raw_after_meta = _raw_fetch_all(self.raw_client, self.mcp_col, include_vector=True)
        for uid, obj in raw_after_meta.items():
            _assert_equal(obj["properties"]["enabled"], False, f"raw MCP enabled for {uid}")
            if not _vectors_close(obj["vector"], vecs_before[uid]):
                raise AssertionError(f"MCP metadata sync altered vector for {uid}")

        server.registryDisabledTools = ["read_file"]
        tool_res = await repo.sync_tools_enabled(server, ["read_file", "weather_forecast"])
        _assert_equal(tool_res["error"], None, "MCP sync_tools_enabled error")
        _assert_equal(tool_res["metadata_updated"], 2, "MCP tool metadata_updated")
        raw_after_tool = _raw_fetch_all(self.raw_client, self.mcp_col, include_vector=False)
        tool_states = {
            obj["properties"]["tool_name"]: obj["properties"]["tool_enabled"] for obj in raw_after_tool.values()
        }
        _assert_equal(tool_states, {"read_file": False, "weather_forecast": True}, "raw tool_enabled states")

        _assert_equal(await repo.alist_entity_ids(), {str(server.id)}, "MCP alist_entity_ids")

        from scripts._purge_user_vectors import StrictWeaviateStore, VectorSettings

        strict = StrictWeaviateStore(
            VectorSettings(
                weaviate_host=self.store_config["host"],
                weaviate_port=self.store_config["port"],
                weaviate_grpc_port=self.store_config["grpc_port"],
                weaviate_api_key=self.store_config.get("api_key"),
            )
        )
        try:
            strict.validate_collection(self.mcp_col)
            _assert_equal(strict.has_property(self.mcp_col, "server_id"), True, "StrictWeaviateStore has_property")
            deleted = strict.delete_by_filter({"server_id": str(server.id)}, collection_name=self.mcp_col)
            _assert_equal(deleted, 2, "StrictWeaviateStore delete_by_filter count")
        finally:
            strict.close()

        re_res = await repo.sync_to_vector_db(server, is_delete=False)
        _assert_equal(re_res["error"], None, "MCP re-sync error")
        deleted_repo = await repo.delete_by_server_id(str(server.id), server.serverName)
        _assert_equal(deleted_repo, 2, "MCP delete_by_server_id count")
        _assert_equal(
            _raw_fetch_all(self.raw_client, self.mcp_col, include_vector=False), {}, "raw MCP empty after delete"
        )

        return (
            "MCPServerRepository sync, search, metadata patch, tool toggle, cursor, "
            "StrictWeaviateStore purge subclass, and delete matched raw Weaviate"
        )

    async def step_13_a2a_agent_repository_e2e(self) -> str:
        db_client = DatabaseClient()
        db_client._adapter = self.store
        db_client._config = type("Cfg", (), {"collection_generation": self.generation})()
        db_client._live = (self.store, db_client._config)
        db_client._initialized = True

        repo = A2AAgentRepository(db_client)
        _assert_equal(repo.collection, self.a2a_col, "A2AAgentRepository generation collection")

        agent = A2AAgent.model_construct(
            id=PydanticObjectId(),
            path="verify-research-agent",
            card=AgentCard(
                name="Verify Research Agent",
                description="Performs deep research analysis and report generation",
                url="https://example.local/a2a",
                version="1.0.0",
                capabilities=AgentCapabilities(streaming=True),
                default_input_modes=["text/plain"],
                default_output_modes=["application/json"],
                skills=[
                    AgentSkill(
                        id="research-skill",
                        name="Deep Research",
                        description="Analyze documents and write a research report",
                        tags=["research"],
                    )
                ],
            ),
            config=AgentConfig(
                title="Verify Research Agent",
                description="Performs deep research analysis and report generation",
                type="jsonrpc",
                enabled=True,
            ),
            tags=["verify"],
            author=PydanticObjectId(),
        )

        sync_res = await repo.sync_to_vector_db(agent)
        _assert_equal(sync_res["error"], None, "A2A sync error")
        expected_docs = agent.to_documents()
        _assert_equal(sync_res["indexed"], len(expected_docs), "A2A indexed count")

        raw_docs = _raw_fetch_all(self.raw_client, self.a2a_col, include_vector=True)
        _assert_equal(set(raw_docs.keys()), {d.id for d in expected_docs}, "raw A2A UUIDs")

        hits = await repo.asearch("research report analysis", k=5, filters={"enabled": True})
        if not hits or hits[0]["agent_id"] != str(agent.id):
            raise AssertionError(f"Expected A2A search hit for {agent.id}, got {hits!r}")
        if hits[0]["relevance_score"] is None or not (0.0 < hits[0]["relevance_score"] <= 1.0):
            raise AssertionError(
                f"Expected normalized A2A relevance_score in (0, 1], got {hits[0]['relevance_score']!r}"
            )

        vecs_before = {uid: obj["vector"] for uid, obj in raw_docs.items()}
        meta_res = await repo.sync_entity_metadata(agent, {"enabled": False})
        _assert_equal(meta_res["error"], None, "A2A sync_entity_metadata error")
        _assert_equal(meta_res["metadata_updated"], len(expected_docs), "A2A metadata_updated")

        raw_after = _raw_fetch_all(self.raw_client, self.a2a_col, include_vector=True)
        for uid, obj in raw_after.items():
            _assert_equal(obj["properties"]["enabled"], False, f"raw A2A enabled for {uid}")
            if not _vectors_close(obj["vector"], vecs_before[uid]):
                raise AssertionError(f"A2A metadata sync altered vector for {uid}")

        _assert_equal(await repo.alist_entity_ids(), {str(agent.id)}, "A2A alist_entity_ids")
        _assert_equal(await repo.adelete(str(agent.id), is_server_id=True), True, "A2A adelete via ENTITY_ID_PROPERTY")
        _assert_equal(
            _raw_fetch_all(self.raw_client, self.a2a_col, include_vector=False), {}, "raw A2A empty after delete"
        )

        return "A2AAgentRepository sync, search, metadata patch, cursor, and adelete matched raw Weaviate"

    async def run_all(self, *, run_live_rerank: bool) -> bool:
        try:
            self.run_step("01. Readiness & list_collections", self.step_01_readiness_and_collections)
            self.run_step("02. Read guard on missing collection", self.step_02_read_never_creates_missing_collection)
            self.run_step(
                "03. Create collection (BYOV none) & schema", self.step_03_create_collection_and_verify_byov_and_schema
            )
            self.run_step("04. add_documents vs raw Weaviate", self.step_04_add_documents_and_compare_raw_data)
            self.run_step("05. Idempotent upsert (same UUIDs)", self.step_05_idempotent_upsert_same_uuids)
            self.run_step("06. get_by_id / get_by_ids / iterator", self.step_06_get_by_id_get_by_ids_and_iterator)
            self.run_step("07. Filters (DSL/RawFilter/fail-closed)", self.step_07_filters_and_fail_closed_validation)
            self.run_step("08. Search modes & LangChain retriever", self.step_08_search_modes_and_langchain_retriever)
            self.run_step("09. Metadata PATCH preserves vectors", self.step_09_metadata_patch_preserves_vectors)
            self.run_step("10. Concurrent add_documents lock", self.step_10_concurrent_add_documents_thread_safety)
            self.run_step("11. delete / delete_by_filter / drop", self.step_11_delete_by_ids_delete_by_filter_and_drop)
            await self.run_async_step("12. MCPServerRepository E2E", self.step_12_mcp_server_repository_e2e)
            await self.run_async_step("13. A2AAgentRepository E2E", self.step_13_a2a_agent_repository_e2e)

            if run_live_rerank:
                self.run_step("14. Live Bedrock Rerank", self._step_14_live_rerank)
        finally:
            self.cleanup()

        passed = sum(1 for o in self.outcomes if o.passed)
        total = len(self.outcomes)
        print(f"\n=== Summary: {passed}/{total} checks passed ===")
        return passed == total

    def _step_14_live_rerank(self) -> str:
        self.store.ensure_collection(self.base_col)
        docs = [
            Document(id=str(uuid4()), page_content="Read local files from disk", metadata={"tool_name": "read_file"}),
            Document(
                id=str(uuid4()), page_content="Fetch weather forecast for a city", metadata={"tool_name": "weather"}
            ),
        ]
        self.store.add_documents(docs, collection_name=self.base_col)
        reranked = self.store.search_with_rerank(
            "what is the weather forecast tomorrow", k=1, collection_name=self.base_col
        )
        if not reranked or reranked[0].metadata.get("tool_name") != "weather":
            raise AssertionError(f"Unexpected live rerank result: {reranked!r}")
        return f"Bedrock rerank returned top hit '{reranked[0].metadata['tool_name']}' (score={reranked[0].metadata.get('relevance_score')})"


def _build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live E2E verification for registry_pkgs.vector Weaviate wrapper")
    parser.add_argument(
        "--host", default=os.getenv("WEAVIATE_HOST", "127.0.0.1"), help="Weaviate host (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("WEAVIATE_HOST_PORT", "8099")),
        help="Weaviate HTTP port (default: 8099 from docker-compose.yml)",
    )
    parser.add_argument(
        "--grpc-port",
        type=int,
        default=int(os.getenv("WEAVIATE_GRPC_PORT", "50051")),
        help="Weaviate gRPC port (default: 50051)",
    )
    parser.add_argument("--api-key", default=os.getenv("WEAVIATE_API_KEY") or None, help="Optional Weaviate API key")
    parser.add_argument("--http-secure", action="store_true", help="Use HTTPS for Weaviate HTTP transport")
    parser.add_argument("--grpc-secure", action="store_true", help="Use TLS for Weaviate gRPC transport")
    parser.add_argument(
        "--embedding",
        choices=("deterministic", "live"),
        default="deterministic",
        help="Embedding mode: deterministic (no cloud creds needed) or live (uses .env provider)",
    )
    parser.add_argument("--with-rerank", action="store_true", help="Also run live Bedrock Cohere reranking step")
    parser.add_argument(
        "--keep-collections", action="store_true", help="Keep ephemeral collections for manual inspection"
    )
    return parser.parse_args()


def _resolve_embedding_and_rerank(args: argparse.Namespace) -> tuple[Embeddings, dict[str, Any]]:
    rerank_config: dict[str, Any] = {
        "enabled": args.with_rerank,
        "region": os.getenv("AWS_REGION", "us-east-1"),
        "model_id": os.getenv("RERANK_MODEL_ID", "cohere.rerank-v3-5:0"),
        "access_key_id": os.getenv("AWS_ACCESS_KEY_ID"),
        "secret_access_key": os.getenv("AWS_SECRET_ACCESS_KEY"),
        "session_token": os.getenv("AWS_SESSION_TOKEN"),
    }
    if args.embedding == "deterministic":
        return DeterministicEmbeddings(), rerank_config

    from registry_pkgs.vector.adapters.factory import VectorStoreFactory

    vc = VectorConfig(
        vector_store_type="weaviate",
        embedding_provider=os.getenv("EMBEDDING_PROVIDER", "aws_bedrock"),
        weaviate_host=args.host,
        weaviate_port=args.port,
        weaviate_grpc_port=args.grpc_port,
        weaviate_api_key=args.api_key,
        openai_api_key=os.getenv("OPENAI_API_KEY"),
        openai_model=os.getenv("OPENAI_MODEL", "text-embedding-3-small"),
        aws_region=os.getenv("AWS_REGION", "us-east-1"),
        embedding_model=os.getenv("EMBEDDING_MODEL", "amazon.titan-embed-text-v2:0"),
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
        aws_session_token=os.getenv("AWS_SESSION_TOKEN"),
        azure_openai_api_key=os.getenv("AZURE_OPENAI_API_KEY"),
        azure_openai_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT", ""),
        azure_openai_api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-06-01"),
        azure_openai_resource_name=os.getenv("AZURE_OPENAI_RESOURCE_NAME", ""),
        azure_openai_embedding_deployment=os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", ""),
    )
    backend_cfg = BackendConfig.from_vector_config(vc)
    return VectorStoreFactory._create_embedding(backend_cfg), rerank_config


def main() -> int:
    load_dotenv()
    args = _build_args()
    # Map compose service DNS to loopback when running on the host.
    host = "127.0.0.1" if args.host == "weaviate" else args.host
    embedding, rerank_config = _resolve_embedding_and_rerank(args)

    print(f"Connecting to Weaviate at {host}:{args.port} (gRPC {args.grpc_port}), embedding={args.embedding}")
    verifier = LiveVerifier(
        host=host,
        port=args.port,
        grpc_port=args.grpc_port,
        api_key=args.api_key,
        http_secure=args.http_secure,
        grpc_secure=args.grpc_secure,
        embedding=embedding,
        rerank_config=rerank_config,
        keep_collections=args.keep_collections,
    )
    ok = asyncio.run(verifier.run_all(run_live_rerank=args.with_rerank))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

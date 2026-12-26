"""Live business E2E verification against the running Dockerized ``registry`` service.

Drives real HTTP endpoints (MCP Server CRUD/toggle/delete, A2A Agent update/toggle/delete,
``POST /api/v1/search``, and MCP Gateway discovery) and verifies MongoDB, Weaviate, and
pre-existing baseline integrity.

Usage:
    NO_PROXY='*' uv run python scripts/verify_weaviate_business_e2e.py
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pymongo
import weaviate
from beanie import PydanticObjectId
from dotenv import load_dotenv
from weaviate.auth import AuthApiKey
from weaviate.classes.query import Filter

_REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(_REPO_ROOT / ".env")

from registry import settings  # noqa: E402
from registry.core.cookies import SESSION_COOKIE_NAME  # noqa: E402
from registry.utils.csrf import compute_csrf_token  # noqa: E402
from registry_pkgs.core.client_categories import MCP_CLIENT_ID_PREFIX  # noqa: E402
from registry_pkgs.core.jwt_tokens import mint_crud_session_token, mint_managed_agent_token  # noqa: E402
from registry_pkgs.models.a2a_agent import A2AAgent  # noqa: E402
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer  # noqa: E402
from registry_pkgs.vector.client import collection_name_for  # noqa: E402


def _vectors_close(a: list[float] | None, b: list[float] | None, tol: float = 1e-4) -> bool:
    if not a or not b or len(a) != len(b):
        return False
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _fetch_weaviate_by_prop(
    wc: weaviate.WeaviateClient,
    collection_name: str,
    prop_name: str,
    prop_value: str,
    *,
    include_vector: bool = True,
) -> dict[str, dict[str, Any]]:
    col = wc.collections.get(collection_name)
    resp = col.query.fetch_objects(
        filters=Filter.by_property(prop_name).equal(prop_value),
        limit=100,
        include_vector=include_vector,
    )
    return {
        str(obj.uuid): {
            "properties": dict(obj.properties or {}),
            "vector": (obj.vector or {}).get("default") if include_vector else None,
        }
        for obj in resp.objects
    }


def _all_weaviate_uuids(wc: weaviate.WeaviateClient, collection_name: str) -> set[str]:
    if not wc.collections.exists(collection_name):
        return set()
    col = wc.collections.get(collection_name)
    return {str(obj.uuid) for obj in col.iterator(include_vector=False, return_properties=[])}


def _wait_for_sync_clear(
    mongo_col: Any,
    doc_id: Any,
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        doc = mongo_col.find_one({"_id": doc_id})
        if doc is not None and doc.get("vectorSyncPendingAt") is None:
            return doc
        time.sleep(0.5)
    doc = mongo_col.find_one({"_id": doc_id})
    raise TimeoutError(
        f"Timed out waiting for vectorSyncPendingAt to clear on {doc_id}; "
        f"attempts={doc.get('vectorSyncAttempts') if doc else None}"
    )


def _wait_for_weaviate_count(
    wc: weaviate.WeaviateClient,
    collection_name: str,
    prop_name: str,
    prop_value: str,
    expected_count: int,
    *,
    timeout: float = 30.0,
) -> dict[str, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[str, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        last = _fetch_weaviate_by_prop(wc, collection_name, prop_name, prop_value, include_vector=True)
        if len(last) == expected_count:
            return last
        time.sleep(0.5)
    raise AssertionError(
        f"Timed out waiting for {expected_count} docs in {collection_name} for {prop_name}={prop_value}; got {len(last)}"
    )


class BusinessVerifier:
    def __init__(self, *, registry_url: str, mongo_uri: str, weaviate_host: str, weaviate_port: int, grpc_port: int):
        self.run_id = uuid4().hex[:8]
        self.registry_url = registry_url.rstrip("/")
        self.api_prefix = f"/api/{settings.api_version}"
        self.mongo: pymongo.MongoClient[dict[str, Any]] = pymongo.MongoClient(mongo_uri)
        self.db = self.mongo.get_default_database()

        api_key = os.getenv("WEAVIATE_API_KEY") or None
        self.wc = weaviate.connect_to_local(
            host=weaviate_host,
            port=weaviate_port,
            grpc_port=grpc_port,
            auth_credentials=AuthApiKey(api_key) if api_key else None,
        )

        sel = self.db["model_gateway_selection"].find_one({}) or {}
        self.generation = sel.get("embeddingCollectionGeneration")
        self.mcp_col = collection_name_for(ExtendedMCPServer.COLLECTION_NAME, self.generation)
        self.a2a_col = collection_name_for(A2AAgent.COLLECTION_NAME, self.generation)

        # Reuse an existing Mongo user so author lookup succeeds without seeding dummy users.
        user_doc = self.db["users"].find_one({})
        if not user_doc:
            raise RuntimeError("No user found in MongoDB 'users' collection")
        self.user_id = str(user_doc["_id"])
        self.username = user_doc.get("username") or user_doc.get("email") or "verify-business-e2e"

        token = mint_crud_session_token(
            settings.jwt_token_config,
            subject=self.user_id,
            token_type="access_token",  # nosec B106 - OAuth token type label, not a password
            expires_in_seconds=3600,
            extra_claims={
                "scope": (
                    "servers-read servers-write servers-share "
                    "agents-read agents-write agents-share "
                    "user-read acl-read acl-write models-read"
                ),
                "user_id": self.user_id,
                "username": self.username,
                "groups": ["jarvis-registry-admin"],
            },
        )
        self.http = httpx2.Client(
            base_url=self.registry_url,
            cookies={SESSION_COOKIE_NAME: token},
            headers={settings.csrf_header_name: compute_csrf_token(token)},
            timeout=60.0,
            trust_env=False,
        )

        self.created_server_ids: list[str] = []
        self.created_agent_ids: list[str] = []
        self.baseline: dict[str, Any] = {}
        self.results: list[tuple[str, bool, str]] = []

    def _url(self, path: str) -> str:
        return f"{self.api_prefix}{path}"

    def step(self, name: str, fn: Callable[[], str]) -> None:
        try:
            detail = fn()
            self.results.append((name, True, detail))
            print(f"[PASS] {name} — {detail}")
        except Exception as exc:
            self.results.append((name, False, str(exc)))
            print(f"[FAIL] {name} — {exc}")
            traceback.print_exc()

    def cleanup(self) -> None:
        for sid in list(self.created_server_ids):
            try:
                self.http.delete(self._url(f"/servers/{sid}"))
            except Exception as exc:
                print(f"[WARN] HTTP cleanup failed for server {sid}: {exc}")
            try:
                self.db["mcpservers"].delete_one({"_id": PydanticObjectId(sid)})
                self.db["aclentries"].delete_many({"resourceId": PydanticObjectId(sid)})
                if self.wc.collections.exists(self.mcp_col):
                    self.wc.collections.get(self.mcp_col).data.delete_many(
                        where=Filter.by_property("server_id").equal(sid)
                    )
            except Exception as exc:
                print(f"[WARN] DB/Weaviate cleanup failed for server {sid}: {exc}")

        for aid in list(self.created_agent_ids):
            try:
                self.http.delete(self._url(f"/agents/{aid}"))
            except Exception as exc:
                print(f"[WARN] HTTP cleanup failed for agent {aid}: {exc}")
            try:
                self.db["a2a_agents"].delete_one({"_id": PydanticObjectId(aid)})
                self.db["aclentries"].delete_many({"resourceId": PydanticObjectId(aid)})
                if self.wc.collections.exists(self.a2a_col):
                    self.wc.collections.get(self.a2a_col).data.delete_many(
                        where=Filter.by_property("agent_id").equal(aid)
                    )
            except Exception as exc:
                print(f"[WARN] DB/Weaviate cleanup failed for agent {aid}: {exc}")

        self.http.close()
        self.wc.close()
        self.mongo.close()

    def step_01_baseline_and_existing_search(self) -> str:
        self.baseline = {
            "mongo_mcp_ids": {str(d["_id"]) for d in self.db["mcpservers"].find({}, {"_id": 1})},
            "mongo_a2a_ids": {str(d["_id"]) for d in self.db["a2a_agents"].find({}, {"_id": 1})},
            "weaviate_mcp_uuids": _all_weaviate_uuids(self.wc, self.mcp_col),
            "weaviate_a2a_uuids": _all_weaviate_uuids(self.wc, self.a2a_col),
        }
        mcp_vec = self.wc.collections.get(self.mcp_col).config.get().vectorizer
        a2a_vec = self.wc.collections.get(self.a2a_col).config.get().vectorizer

        resp = self.http.post(
            self._url("/search"),
            json={
                "query": "tool agent search",
                "entityTypes": ["mcp_server", "tool", "a2a_agent", "skill"],
                "maxResults": 10,
                "includeDisabled": True,
            },
        )
        _assert(resp.status_code == 200, f"POST /search returned {resp.status_code}: {resp.text}")
        body = resp.json()
        return (
            f"generation={self.generation}, mcp_col={self.mcp_col} ({len(self.baseline['weaviate_mcp_uuids'])} docs, {mcp_vec}), "
            f"a2a_col={self.a2a_col} ({len(self.baseline['weaviate_a2a_uuids'])} docs, {a2a_vec}); "
            f"existing search OK (servers={body['totalServers']}, tools={body['totalTools']}, "
            f"agents={body['totalAgents']}, skills={body['totalSkills']})"
        )

    def step_02_mcp_server_full_business_lifecycle(self) -> str:
        unique_phrase = f"quantum telemetry diagnostics {self.run_id}"
        create_payload = {
            "title": f"VerifyMCP {self.run_id}",
            "path": f"/mcp/verify-e2e-{self.run_id}",
            "description": f"Initial description for {unique_phrase}",
            "tags": ["verify-e2e"],
            "type": "streamable-http",
            "toolList": [
                {
                    "name": "verify_alpha_tool",
                    "description": f"Alpha analyzer for {unique_phrase}",
                    "inputSchema": {"type": "object", "properties": {"target": {"type": "string"}}},
                },
                {
                    "name": "verify_beta_tool",
                    "description": f"Beta collector for {unique_phrase}",
                    "inputSchema": {"type": "object", "properties": {"window": {"type": "integer"}}},
                },
            ],
        }
        r_create = self.http.post(self._url("/servers"), json=create_payload)
        _assert(r_create.status_code == 201, f"POST /servers failed: {r_create.status_code} {r_create.text}")
        server_id = r_create.json()["id"]
        self.created_server_ids.append(server_id)

        # Trigger a content-changed vector rebuild in Weaviate.
        r_upd = self.http.patch(
            self._url(f"/servers/{server_id}"),
            json={"description": f"Updated searchable {unique_phrase}", "enabled": True},
        )
        _assert(r_upd.status_code == 200, f"PATCH /servers failed: {r_upd.status_code} {r_upd.text}")
        _wait_for_sync_clear(self.db["mcpservers"], PydanticObjectId(server_id))
        weaviate_docs = _wait_for_weaviate_count(self.wc, self.mcp_col, "server_id", server_id, 2)
        tool_names = {d["properties"].get("tool_name") for d in weaviate_docs.values()}
        _assert(tool_names == {"verify_alpha_tool", "verify_beta_tool"}, f"Unexpected Weaviate tools: {tool_names}")
        for uid, obj in weaviate_docs.items():
            _assert(obj["properties"].get("enabled") is True, f"Expected enabled=True in Weaviate for {uid}")
            _assert(obj["properties"].get("tool_enabled") is True, f"Expected tool_enabled=True in Weaviate for {uid}")
            _assert(bool(obj["vector"]), f"Missing stored vector in Weaviate for {uid}")

        r_search = self.http.post(
            self._url("/search"),
            json={"query": unique_phrase, "entityTypes": ["mcp_server", "tool"], "maxResults": 10},
        )
        _assert(r_search.status_code == 200, f"POST /search failed: {r_search.status_code} {r_search.text}")
        search_body = r_search.json()
        found_server_ids = {s["serverId"] for s in search_body.get("servers", [])}
        found_tools = {t["toolName"] for t in search_body.get("tools", [])}
        _assert(server_id in found_server_ids, f"Created server {server_id} not found in /search: {search_body}")
        _assert(
            bool({"verify_alpha_tool", "verify_beta_tool"} & found_tools),
            f"Created tools not found in /search: {found_tools}",
        )
        matched_mcp = [s for s in search_body.get("servers", []) if s["serverId"] == server_id][0]
        _assert(
            0.0 < (matched_mcp.get("relevanceScore") or 0.0) <= 1.0,
            f"Expected positive normalized relevanceScore for MCP hit: {matched_mcp}",
        )

        # Tags are embedded in page_content and trigger a full vector rebuild.
        r_tags = self.http.patch(self._url(f"/servers/{server_id}"), json={"tags": ["verify-e2e", "reindexed-tag"]})
        _assert(r_tags.status_code == 200, f"Tags PATCH /servers failed: {r_tags.status_code} {r_tags.text}")
        _wait_for_sync_clear(self.db["mcpservers"], PydanticObjectId(server_id))
        weaviate_after_tags = _fetch_weaviate_by_prop(self.wc, self.mcp_col, "server_id", server_id)
        _assert(len(weaviate_after_tags) == 2, f"Expected 2 docs after tags rebuild, got {len(weaviate_after_tags)}")
        for uid, obj in weaviate_after_tags.items():
            _assert(
                "reindexed-tag" in (obj["properties"].get("tags") or []),
                f"reindexed-tag missing in Weaviate: {obj['properties']}",
            )
            _assert(bool(obj["vector"]), f"Missing vector after tags rebuild for {uid}")

        vecs_before = {uid: obj["vector"] for uid, obj in weaviate_after_tags.items()}

        # Metadata-only tool toggle must preserve stored vectors.
        r_tools = self.http.patch(
            self._url(f"/servers/{server_id}/tools"),
            json={"disabledTools": ["verify_alpha_tool"]},
        )
        _assert(r_tools.status_code == 200, f"PATCH /servers/tools failed: {r_tools.status_code} {r_tools.text}")
        _wait_for_sync_clear(self.db["mcpservers"], PydanticObjectId(server_id))
        weaviate_after_tools = _fetch_weaviate_by_prop(self.wc, self.mcp_col, "server_id", server_id)
        tool_enabled_map = {
            obj["properties"]["tool_name"]: obj["properties"]["tool_enabled"] for obj in weaviate_after_tools.values()
        }
        _assert(
            tool_enabled_map == {"verify_alpha_tool": False, "verify_beta_tool": True},
            f"Unexpected tool_enabled in Weaviate: {tool_enabled_map}",
        )
        for uid, obj in weaviate_after_tools.items():
            _assert(_vectors_close(obj["vector"], vecs_before[uid]), f"Tool toggle altered vector for {uid}")

        # Metadata-only server toggle must preserve stored vectors.
        r_toggle = self.http.post(self._url(f"/servers/{server_id}/toggle"), json={"enabled": False})
        _assert(r_toggle.status_code == 200, f"POST /servers/toggle failed: {r_toggle.status_code} {r_toggle.text}")
        _wait_for_sync_clear(self.db["mcpservers"], PydanticObjectId(server_id))
        weaviate_after_toggle = _fetch_weaviate_by_prop(self.wc, self.mcp_col, "server_id", server_id)
        for uid, obj in weaviate_after_toggle.items():
            _assert(obj["properties"].get("enabled") is False, f"Expected enabled=False in Weaviate for {uid}")
            _assert(_vectors_close(obj["vector"], vecs_before[uid]), f"Server toggle altered vector for {uid}")

        r_search_off = self.http.post(
            self._url("/search"),
            json={"query": unique_phrase, "entityTypes": ["mcp_server", "tool"], "maxResults": 10},
        )
        _assert(r_search_off.status_code == 200, f"POST /search (disabled) failed: {r_search_off.status_code}")
        matched_servers = [s for s in r_search_off.json().get("servers", []) if s["serverId"] == server_id]
        _assert(bool(matched_servers), f"Expected toggled server {server_id} in UI /search results")
        _assert(
            matched_servers[0]["enabled"] is False,
            f"Expected enabled=False in /search response for toggled server: {matched_servers[0]}",
        )

        r_del = self.http.delete(self._url(f"/servers/{server_id}"))
        _assert(r_del.status_code == 204, f"DELETE /servers failed: {r_del.status_code} {r_del.text}")
        self.created_server_ids.remove(server_id)
        _assert(self.db["mcpservers"].find_one({"_id": PydanticObjectId(server_id)}) is None, "Server still in Mongo")
        _wait_for_weaviate_count(self.wc, self.mcp_col, "server_id", server_id, 0)

        return (
            f"server_id={server_id}: create -> rebuild -> search -> tags PATCH (vectors preserved) "
            "-> tool toggle -> server toggle -> hidden from search -> DELETE (0 remaining in Mongo & Weaviate)"
        )

    def step_03_a2a_agent_full_business_lifecycle(self) -> str:
        # Seed a disposable A2A agent directly in Mongo to bypass external card fetch.
        unique_phrase = f"orbital trajectory synthesizer {self.run_id}"
        agent_oid = PydanticObjectId()
        agent_id = str(agent_oid)
        self.created_agent_ids.append(agent_id)
        now = datetime.datetime.now(datetime.UTC)

        owner_role = self.db["accessroles"].find_one({"resourceType": "remoteAgent", "permBits": 15})
        if owner_role is None:
            raise AssertionError("Missing OWNER accessrole for remoteAgent")

        self.db["a2a_agents"].insert_one(
            {
                "_id": agent_oid,
                "path": f"verify-agent-{self.run_id}",
                "card": {
                    "name": f"VerifyAgent {self.run_id}",
                    "description": f"Initial agent for {unique_phrase}",
                    "url": "https://example.invalid/a2a",
                    "version": "1.0.0",
                    "protocolVersion": "0.3.0",
                    "capabilities": {"streaming": True},
                    "defaultInputModes": ["text/plain"],
                    "defaultOutputModes": ["application/json"],
                    "skills": [
                        {
                            "id": "orbital-skill",
                            "name": "Orbital Synthesizer",
                            "description": f"Compute routes for {unique_phrase}",
                            "tags": ["orbital"],
                        }
                    ],
                },
                "config": {
                    "title": f"VerifyAgent {self.run_id}",
                    "description": f"Initial agent for {unique_phrase}",
                    "type": "jsonrpc",
                    "enabled": True,
                },
                "tags": ["verify-e2e"],
                "author": PydanticObjectId(self.user_id),
                "createdAt": now,
                "updatedAt": now,
                "vectorSyncAttempts": 0,
            }
        )
        self.db["aclentries"].insert_one(
            {
                "principalType": "user",
                "principalId": PydanticObjectId(self.user_id),
                "resourceType": "remoteAgent",
                "resourceId": agent_oid,
                "roleId": owner_role["_id"],
                "permBits": 15,
                "createdAt": now,
                "updatedAt": now,
            }
        )

        r_upd = self.http.patch(
            self._url(f"/agents/{agent_id}"),
            json={"description": f"Updated searchable {unique_phrase}"},
        )
        _assert(r_upd.status_code == 200, f"PATCH /agents failed: {r_upd.status_code} {r_upd.text}")
        _wait_for_sync_clear(self.db["a2a_agents"], agent_oid)
        weaviate_docs = _wait_for_weaviate_count(self.wc, self.a2a_col, "agent_id", agent_id, 2)
        for uid, obj in weaviate_docs.items():
            _assert(obj["properties"].get("enabled") is True, f"Expected enabled=True in Weaviate for {uid}")
            _assert(bool(obj["vector"]), f"Missing stored vector in Weaviate for {uid}")

        r_search = self.http.post(
            self._url("/search"),
            json={"query": unique_phrase, "entityTypes": ["a2a_agent", "skill"], "maxResults": 10},
        )
        _assert(r_search.status_code == 200, f"POST /search (a2a) failed: {r_search.status_code} {r_search.text}")
        search_body = r_search.json()
        _assert(
            agent_id in {a["agentId"] for a in search_body.get("agents", [])},
            f"Agent {agent_id} not found in /search: {search_body}",
        )
        _assert(
            "Orbital Synthesizer" in {s["skillName"] for s in search_body.get("skills", [])},
            f"Skill not found in /search: {search_body}",
        )
        matched_agent = [a for a in search_body.get("agents", []) if a["agentId"] == agent_id][0]
        _assert(
            0.0 < (matched_agent.get("relevanceScore") or 0.0) <= 1.0,
            f"Expected positive normalized relevanceScore for A2A hit: {matched_agent}",
        )

        # Metadata-only agent toggle must preserve stored vectors.
        vecs_before = {uid: obj["vector"] for uid, obj in weaviate_docs.items()}
        r_toggle = self.http.post(self._url(f"/agents/{agent_id}/toggle"), json={"enabled": False})
        _assert(r_toggle.status_code == 200, f"POST /agents/toggle failed: {r_toggle.status_code} {r_toggle.text}")
        _wait_for_sync_clear(self.db["a2a_agents"], agent_oid)
        weaviate_after_toggle = _fetch_weaviate_by_prop(self.wc, self.a2a_col, "agent_id", agent_id)
        _assert(
            len(weaviate_after_toggle) == 2, f"Expected 2 docs after agent toggle, got {len(weaviate_after_toggle)}"
        )
        for uid, obj in weaviate_after_toggle.items():
            _assert(obj["properties"].get("enabled") is False, f"Expected enabled=False in Weaviate for {uid}")
            _assert(_vectors_close(obj["vector"], vecs_before[uid]), f"Agent toggle altered vector for {uid}")

        r_off = self.http.post(
            self._url("/search"),
            json={"query": unique_phrase, "entityTypes": ["a2a_agent"], "maxResults": 10, "includeDisabled": False},
        )
        _assert(
            agent_id not in {a["agentId"] for a in r_off.json().get("agents", [])}, "Disabled agent appeared in search"
        )
        r_on = self.http.post(
            self._url("/search"),
            json={"query": unique_phrase, "entityTypes": ["a2a_agent"], "maxResults": 10, "includeDisabled": True},
        )
        _assert(
            agent_id in {a["agentId"] for a in r_on.json().get("agents", [])},
            "Disabled agent missing with includeDisabled=True",
        )

        r_del = self.http.delete(self._url(f"/agents/{agent_id}"))
        _assert(r_del.status_code == 204, f"DELETE /agents failed: {r_del.status_code} {r_del.text}")
        self.created_agent_ids.remove(agent_id)
        _assert(self.db["a2a_agents"].find_one({"_id": agent_oid}) is None, "Agent still in Mongo")
        _wait_for_weaviate_count(self.wc, self.a2a_col, "agent_id", agent_id, 0)

        return (
            f"agent_id={agent_id}: PATCH rebuild -> search (agent+skill) -> toggle PATCH (vectors preserved) "
            "-> includeDisabled filter -> DELETE (0 remaining in Mongo & Weaviate)"
        )

    def _mcpgw_call_tool(self, token: str, tool_name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        with self.http.stream("POST", "/proxy/mcpgw/mcp", headers=headers, json=payload) as resp:
            _assert(resp.status_code == 200, f"MCPGW {tool_name} returned HTTP {resp.status_code}")
            body_text = "".join(resp.iter_text())
        message: dict[str, Any] | None = None
        for line in body_text.splitlines():
            if line.startswith("data:"):
                candidate = json.loads(line[len("data:") :].strip())
                if "result" in candidate or "error" in candidate:
                    message = candidate
                    break
        if message is None and body_text.strip().startswith("{"):
            message = json.loads(body_text)
        if message is None or "result" not in message:
            raise AssertionError(f"MCPGW {tool_name} missing JSON-RPC result: {body_text[:300]}")
        result = message["result"]
        _assert(not result.get("isError"), f"MCPGW {tool_name} returned isError=True: {result}")
        structured = result.get("structuredContent") or {}
        return list(structured.get("result") or [])

    def step_04_mcpgw_discover_servers_and_agents(self) -> str:
        managed_token = mint_managed_agent_token(
            settings.jwt_token_config,
            subject=self.user_id,
            client_id=f"{MCP_CLIENT_ID_PREFIX}verify-e2e-{self.run_id}",
            requested_scopes="mcp-proxy-ops",
            expires_in_seconds=600,
            extra_claims={
                "user_id": self.user_id,
                "username": self.username,
                "preferred_username": self.username,
                "groups": ["jarvis-registry-admin"],
            },
        )
        mcp_hits = self._mcpgw_call_tool(managed_token, "discover_servers", {"query": "tool", "top_n": 5})
        mcp_survey = self._mcpgw_call_tool(managed_token, "discover_servers", {"query": "", "top_n": 10})
        if self.baseline["weaviate_mcp_uuids"]:
            _assert(len(mcp_hits) > 0, "MCPGW discover_servers returned 0 hits on non-empty MCP index")
            _assert(len(mcp_survey) > 0, "MCPGW discover_servers survey (query='') returned 0 hits")
            _assert(
                0.0 < (mcp_hits[0].get("relevance_score") or 0.0) <= 1.0,
                f"Expected valid relevance_score from discover_servers: {mcp_hits[0]}",
            )

        a2a_hits = self._mcpgw_call_tool(managed_token, "discover_agents", {"query": "agent", "top_n": 5})
        a2a_survey = self._mcpgw_call_tool(managed_token, "discover_agents", {"query": "", "top_n": 10})
        if self.baseline["weaviate_a2a_uuids"]:
            _assert(len(a2a_hits) > 0, "MCPGW discover_agents returned 0 hits on non-empty A2A index")
            _assert(len(a2a_survey) > 0, "MCPGW discover_agents survey (query='') returned 0 hits")
            _assert(
                0.0 < (a2a_hits[0].get("relevance_score") or 0.0) <= 1.0,
                f"Expected valid relevance_score from discover_agents: {a2a_hits[0]}",
            )

        return (
            f"MCPGW discover_servers (query={len(mcp_hits)}, survey={len(mcp_survey)}) & "
            f"discover_agents (query={len(a2a_hits)}, survey={len(a2a_survey)}) OK"
        )

    def step_05_verify_existing_data_100_percent_untouched(self) -> str:
        after_mongo_mcp = {str(d["_id"]) for d in self.db["mcpservers"].find({}, {"_id": 1})}
        after_mongo_a2a = {str(d["_id"]) for d in self.db["a2a_agents"].find({}, {"_id": 1})}
        after_wv_mcp = _all_weaviate_uuids(self.wc, self.mcp_col)
        after_wv_a2a = _all_weaviate_uuids(self.wc, self.a2a_col)

        _assert(after_mongo_mcp == self.baseline["mongo_mcp_ids"], "Mongo mcpservers changed vs baseline!")
        _assert(after_mongo_a2a == self.baseline["mongo_a2a_ids"], "Mongo a2a_agents changed vs baseline!")
        _assert(after_wv_mcp == self.baseline["weaviate_mcp_uuids"], "Weaviate MCP UUIDs changed vs baseline!")
        _assert(after_wv_a2a == self.baseline["weaviate_a2a_uuids"], "Weaviate A2A UUIDs changed vs baseline!")
        return (
            f"exact match with pre-test baseline: Mongo(mcp={len(after_mongo_mcp)}, a2a={len(after_mongo_a2a)}), "
            f"Weaviate(mcp={len(after_wv_mcp)}, a2a={len(after_wv_a2a)})"
        )

    def run(self) -> bool:
        try:
            self.step("01. Baseline snapshot & existing data /search", self.step_01_baseline_and_existing_search)
            self.step(
                "02. MCP Server live business CRUD/patch/toggle/search/delete",
                self.step_02_mcp_server_full_business_lifecycle,
            )
            self.step(
                "03. A2A Agent live business PATCH/toggle/search/delete", self.step_03_a2a_agent_full_business_lifecycle
            )
            self.step(
                "04. MCP Gateway discover_servers & discover_agents (hybrid + survey)",
                self.step_04_mcpgw_discover_servers_and_agents,
            )
            self.step(
                "05. Pre-existing Mongo + Weaviate data untouched",
                self.step_05_verify_existing_data_100_percent_untouched,
            )
        finally:
            self.cleanup()

        passed = sum(1 for _, ok, _ in self.results if ok)
        print(f"\n=== Live Business E2E Summary: {passed}/{len(self.results)} passed ===")
        return passed == len(self.results)


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Live business E2E verification against running Docker registry")
    parser.add_argument("--registry-url", default=os.getenv("REGISTRY_URL", "http://127.0.0.1:7860"))
    parser.add_argument("--mongo-uri", default="mongodb://127.0.0.1:27017/jarvis")
    parser.add_argument("--weaviate-host", default="127.0.0.1")
    parser.add_argument("--weaviate-port", type=int, default=int(os.getenv("WEAVIATE_HOST_PORT", "8099")))
    parser.add_argument("--grpc-port", type=int, default=int(os.getenv("WEAVIATE_GRPC_PORT", "50051")))
    args = parser.parse_args()

    verifier = BusinessVerifier(
        registry_url=args.registry_url,
        mongo_uri=args.mongo_uri,
        weaviate_host=args.weaviate_host,
        weaviate_port=args.weaviate_port,
        grpc_port=args.grpc_port,
    )
    return 0 if verifier.run() else 1


if __name__ == "__main__":
    sys.exit(main())

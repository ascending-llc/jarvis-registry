"""Unit and in-process protocol tests for SEP-2640 (io.modelcontextprotocol/skills) on mcpgw."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import httpx2
import pytest
import yaml
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, DiscoverRequest, DiscoverResult, Request, TextResourceContents

from registry.core.proxy_call import CONSENT_EXEMPT_METHODS
from registry.mcpgw import server as gateway
from registry.mcpgw.skills_extension import (
    BUILTIN_GATEWAY_SKILL_URI,
    SKILLS_EXTENSION_ID,
    GetSkillResult,
    ListSkillsResult,
    build_accessible_skills,
    synthesize_server_instructions_skill,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from registry.container import RegistryContainer

_USER_ID = "000000000000000000000001"
_SERVER_ID = "000000000000000000000002"
_LONG_INSTRUCTIONS = (
    "Always inspect features.md first.\n"
    + "Use exact enum values for location (New York, Chicago, Los Angeles).\n" * 20
    + "FINAL_UNTRUNCATED_MARKER_9999"
)


class _ListSkillsRequest(Request):
    method: str = "skills/list"
    params: dict[str, Any] = {}


class _GetSkillRequest(Request):
    method: str = "skills/get"
    params: dict[str, Any]


def _fake_server(
    *,
    server_id: str = _SERVER_ID,
    server_name: str = "servereverything-test",
    path: str = "/servereverything",
    instructions: str | None = _LONG_INSTRUCTIONS,
) -> Any:
    config: dict[str, Any] = {}
    if instructions is not None:
        config["serverInstructions"] = instructions
    return SimpleNamespace(id=server_id, serverName=server_name, path=path, config=config)


@asynccontextmanager
async def _mcpgw_client(
    *,
    mode: str,
    servers: list[Any],
    allowed_ids: list[str] | None = None,
) -> AsyncIterator[Client]:
    acl_service = SimpleNamespace(
        get_accessible_resource_ids=AsyncMock(
            return_value=allowed_ids if allowed_ids is not None else [str(s.id) for s in servers]
        )
    )
    server_service = SimpleNamespace(list_servers=AsyncMock(return_value=(servers, len(servers))))

    def reject_request(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"Unexpected outgoing HTTP request: {request.method} {request.url}")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(reject_request)) as proxy_client:
        container = cast(
            "RegistryContainer",
            SimpleNamespace(
                mcpgw_downstream_transport=proxy_client,
                a2a_client_registry=object(),
                server_service=server_service,
                mcp_server_repo=object(),
                a2a_agent_repo=object(),
                search_service=object(),
                mcpgw_downstream_response_cache=object(),
                downstream_era_cache=object(),
                oauth_service=object(),
                client_info_store=object(),
                acl_service=acl_service,
                consent_store=object(),
                pending_consent_store=object(),
            ),
        )
        from registry.mcpgw import native_primitives

        original_load = native_primitives._load_accessible_enabled_servers

        async def patched_load(ctx):
            if getattr(ctx, "request", None) is None:
                ctx = SimpleNamespace(
                    lifespan_context=ctx.lifespan_context,
                    request=SimpleNamespace(state=SimpleNamespace(user={"user_id": _USER_ID}), headers={}),
                )
            return await original_load(ctx)

        native_primitives._load_accessible_enabled_servers = patched_load
        try:
            app = gateway.create_gateway_mcp_app(container_provider=lambda: container)
            async with Client(app, mode=mode) as client:
                yield client
        finally:
            native_primitives._load_accessible_enabled_servers = original_load


def test_synthesize_skill_roundtrips_yaml_frontmatter_and_sha256() -> None:
    srv = _fake_server()
    synthesized = synthesize_server_instructions_skill(srv, set())
    assert synthesized is not None

    entry = synthesized.entry
    assert entry.uri == "skill://servereverything-guide/SKILL.md"
    assert entry.frontmatter["name"] == "servereverything-guide"
    assert entry.frontmatter["metadata"]["server_id"] == _SERVER_ID
    assert len(entry.resources) == 1

    raw_bytes = synthesized.content.encode("utf-8")
    assert entry.resources[0].size == len(raw_bytes)
    assert entry.resources[0].digest == f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
    assert "FINAL_UNTRUNCATED_MARKER_9999" in synthesized.content

    # SEP-2640 requires exact field-for-field frontmatter parity with SKILL.md YAML.
    _, yaml_block, _body = synthesized.content.split("---", 2)
    assert yaml.safe_load(yaml_block) == entry.frontmatter


def test_build_accessible_skills_skips_empty_and_disambiguates_collisions() -> None:
    s1 = _fake_server(server_id="000000000000000000000101", path="/demo")
    s2 = _fake_server(server_id="000000000000000000000102", path="/demo")
    s3 = _fake_server(server_id="000000000000000000000103", path="/empty", instructions="   ")

    skills = build_accessible_skills([s1, s2, s3])
    assert set(skills.keys()) == {
        BUILTIN_GATEWAY_SKILL_URI,
        "skill://demo-guide/SKILL.md",
        "skill://demo-000102-guide/SKILL.md",
    }


def test_consent_exempt_methods_includes_skills_list_only() -> None:
    assert "skills/list" in CONSENT_EXEMPT_METHODS
    assert "skills/get" not in CONSENT_EXEMPT_METHODS
    assert "resources/read" not in CONSENT_EXEMPT_METHODS


@pytest.mark.asyncio
async def test_sep2640_negotiation_and_full_skill_read_on_2026_07_28() -> None:
    srv = _fake_server()
    async with _mcpgw_client(mode="2026-07-28", servers=[srv]) as client:
        discovered = await client.session.send_request(DiscoverRequest(), DiscoverResult)
        assert discovered.capabilities.resources is not None
        assert discovered.capabilities.extensions == {SKILLS_EXTENSION_ID: {}}

        listed = await client.session.send_request(_ListSkillsRequest(), ListSkillsResult)
        assert [s.uri for s in listed.skills] == [
            BUILTIN_GATEWAY_SKILL_URI,
            "skill://servereverything-guide/SKILL.md",
        ]
        entry = listed.skills[1]
        assert entry.uri == "skill://servereverything-guide/SKILL.md"

        fetched = await client.session.send_request(_GetSkillRequest(params={"uri": entry.uri}), GetSkillResult)
        assert fetched.skill == entry

        read_result = await client.read_resource(entry.uri)
        assert len(read_result.contents) == 1
        content = read_result.contents[0]
        assert isinstance(content, TextResourceContents)
        assert content.mime_type == "text/markdown"
        raw_bytes = content.text.encode("utf-8")
        assert len(raw_bytes) == entry.resources[0].size
        assert f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}" == entry.resources[0].digest
        assert "FINAL_UNTRUNCATED_MARKER_9999" in content.text

        # Unknown or unauthorized URI must return -32602 (INVALID_PARAMS).
        with pytest.raises(MCPError) as exc_info:
            await client.session.send_request(
                _GetSkillRequest(params={"uri": "skill://secret-guide/SKILL.md"}), GetSkillResult
            )
        assert exc_info.value.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_sep2640_extension_hidden_on_legacy_protocol_version() -> None:
    srv = _fake_server()
    async with _mcpgw_client(mode="legacy", servers=[srv]) as client:
        assert client.server_capabilities.extensions is None

from collections.abc import AsyncIterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bson import ObjectId

from registry.services.search.external_service import ExternalVectorSearchService
from registry_pkgs.models.enums import MCPEntityType
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.models.mcp_resource_capture import (
    RESOURCE_CAPTURE_KEY,
    RESOURCE_CAPTURE_REVISION,
    create_resource_capture,
)
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository


@contextmanager
def _current_auth(servers: list[dict]):
    """Patch the read-time auth lookup that guards concrete resource documents."""

    for server in servers:
        config = server["config"]
        config["resources"] = [{"uri": "shared://fixture"}]
        proof = create_resource_capture(config, config["resources"])
        if proof:
            proof["revision"] = "fixture-capture"
        config[RESOURCE_CAPTURE_KEY] = proof

    async def cursor() -> AsyncIterator[dict]:
        for server in servers:
            yield server

    collection = MagicMock()
    collection.with_options.return_value = collection
    collection.find.side_effect = lambda *_: cursor()
    with patch.object(ExtendedMCPServer, "get_pymongo_collection", return_value=collection):
        yield collection


@pytest.fixture(autouse=True)
def _empty_resource_capture_database(monkeypatch: pytest.MonkeyPatch) -> None:
    async def cursor():
        for item in ():
            yield item

    collection = MagicMock()
    collection.with_options.return_value = collection
    collection.find.side_effect = lambda *args, **kwargs: cursor()
    monkeypatch.setattr(ExtendedMCPServer, "get_pymongo_collection", lambda: collection)


def _service() -> ExternalVectorSearchService:
    return ExternalVectorSearchService(mcp_server_repo=MagicMock(spec=MCPServerRepository, db_client=MagicMock()))


def _tool_doc(*, server_id, server_name, path, tool_name, score, enabled=True, tags=None, desc="a tool"):
    """Shape returned by ExtendedMCPServer.from_document for a reranked tool document."""
    return {
        "server_id": server_id,
        "server_name": server_name,
        "entity_type": MCPEntityType.TOOL,
        "path": path,
        "is_enabled": enabled,
        "tags": tags or [],
        "relevance_score": score,
        "description": desc,
        "match_context": desc[:200],
        "tool_name": tool_name,
    }


def _resource_doc(*, server_id, server_name, path, resource_name, score, desc="a resource"):
    return {
        "server_id": server_id,
        "server_name": server_name,
        "entity_type": MCPEntityType.RESOURCE,
        "path": path,
        "is_enabled": True,
        "tags": [],
        "relevance_score": score,
        "description": desc,
        "match_context": desc[:200],
        "resource_name": resource_name,
        RESOURCE_CAPTURE_REVISION: "fixture-capture",
        "resource_kind": "concrete",
    }


def _prompt_doc(*, server_id, server_name, path, prompt_name, score, desc="a prompt"):
    return {
        "server_id": server_id,
        "server_name": server_name,
        "entity_type": MCPEntityType.PROMPT,
        "path": path,
        "is_enabled": True,
        "tags": [],
        "relevance_score": score,
        "description": desc,
        "match_context": desc[:200],
        "prompt_name": prompt_name,
    }


def _service_returning(docs: list[dict]) -> ExternalVectorSearchService:
    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.asearch_with_rerank = AsyncMock(return_value=docs)
    return ExternalVectorSearchService(mcp_server_repo=repo)


def _fake_server(*, enabled: object = True, config: dict | None = None):
    config = {"enabled": enabled, "title": "Test", "description": "desc"} if config is None else config
    return SimpleNamespace(
        serverName="test-server",
        path="/test",
        tags=["t"],
        numTools=2,
        numStars=0,
        config=config,
        is_enabled=ExtendedMCPServer.is_enabled.fget(SimpleNamespace(config=config)),
    )


def test_servers_to_results_is_enabled_from_config_enabled():
    service = _service()

    results = service._servers_to_results([_fake_server(enabled=True)])

    assert len(results) == 1
    assert results[0]["is_enabled"] is True
    assert "status" not in results[0]


def test_servers_to_results_disabled_when_config_enabled_false():
    service = _service()

    results = service._servers_to_results([_fake_server(enabled=False)])

    assert results[0]["is_enabled"] is False
    assert "status" not in results[0]


def test_servers_to_results_disabled_when_enabled_missing():
    service = _service()
    server = _fake_server(config={"title": "t"})

    results = service._servers_to_results([server])

    assert results[0]["is_enabled"] is False


def test_servers_to_results_requires_boolean_enabled():
    service = _service()

    results = service._servers_to_results([_fake_server(enabled="true")])

    assert results[0]["is_enabled"] is False


async def test_search_mixed_returns_servers_and_tools_keys():
    # Regression: previously returned {"servers","agents"} and crashed on dict.config
    service = _service_returning(
        [_tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="send", score=0.9)]
    )

    result = await service.search_mixed(query="send email", entity_types=["mcp_server", "tool"], max_results=10)

    assert set(result.keys()) == {"servers", "tools"}
    assert len(result["tools"]) == 1
    assert len(result["servers"]) == 1


async def test_search_mixed_groups_tools_under_server():
    docs = [
        _tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="send", score=0.9, tags=["mail"]),
        _tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="draft", score=0.7),
        _tool_doc(server_id="s2", server_name="Weather", path="/weather", tool_name="forecast", score=0.5),
    ]
    service = _service_returning(docs)

    result = await service.search_mixed(query="send email", entity_types=["mcp_server", "tool"], max_results=10)

    assert len(result["tools"]) == 3
    servers = {s["server_name"]: s for s in result["servers"]}
    assert set(servers) == {"Email", "Weather"}
    # server score is the max of its matched tools; both matched tools are grouped under it
    assert servers["Email"]["relevance_score"] == 0.9
    assert servers["Email"]["server_id"] == "s1"
    assert len(servers["Email"]["matching_tools"]) == 2
    assert servers["Email"]["tags"] == ["mail"]
    assert servers["Email"]["is_enabled"] is True


async def test_search_mixed_respects_entity_filter_tool_only():
    service = _service_returning(
        [_tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="send", score=0.9)]
    )

    result = await service.search_mixed(query="x", entity_types=["tool"], max_results=10)

    assert len(result["tools"]) == 1
    assert result["servers"] == []


async def test_search_mixed_respects_entity_filter_server_only():
    service = _service_returning(
        [_tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="send", score=0.9)]
    )

    result = await service.search_mixed(query="x", entity_types=["mcp_server"], max_results=10)

    assert len(result["servers"]) == 1
    assert result["tools"] == []


async def test_search_mixed_server_search_includes_resource_and_prompt_docs():
    shared_id = ObjectId()
    docs = [
        _resource_doc(
            server_id=str(shared_id),
            server_name="Docs",
            path="/docs",
            resource_name="manual",
            score=0.8,
            desc="server manual resource",
        ),
        _prompt_doc(
            server_id="s2",
            server_name="Writer",
            path="/writer",
            prompt_name="compose",
            score=0.7,
            desc="server writing prompt",
        ),
    ]
    service = _service_returning(docs)

    with _current_auth([{"_id": shared_id, "config": {"apiKey": {"key": "k"}}}]):
        result = await service.search_mixed(query="manual", entity_types=["mcp_server"], max_results=10)

    servers = {s["server_name"]: s for s in result["servers"]}
    assert set(servers) == {"Docs", "Writer"}
    assert result["tools"] == []
    assert servers["Docs"]["match_context"] == "server manual resource"
    assert servers["Docs"]["matching_tools"] == []


async def test_search_mixed_tool_only_filters_out_resource_and_prompt_docs():
    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.asearch_with_rerank = AsyncMock(return_value=[])
    service = ExternalVectorSearchService(mcp_server_repo=repo)

    result = await service.search_mixed(query="manual", entity_types=["tool"], max_results=10)

    repo.asearch_with_rerank.assert_awaited_once()
    assert repo.asearch_with_rerank.await_args.kwargs["filters"] == {"entity_type": [MCPEntityType.TOOL]}
    assert result == {"servers": [], "tools": []}


async def test_search_mixed_combined_search_returns_resource_backed_server_but_only_tool_results():
    server_id = str(ObjectId())
    docs = [
        _resource_doc(server_id=server_id, server_name="Docs", path="/docs", resource_name="manual", score=0.95),
        _tool_doc(server_id=server_id, server_name="Docs", path="/docs", tool_name="search", score=0.5),
    ]
    service = _service_returning(docs)

    with _current_auth([{"_id": ObjectId(server_id), "config": {}}]):
        result = await service.search_mixed(query="docs", entity_types=["mcp_server", "tool"], max_results=10)

    assert len(result["servers"]) == 1
    assert result["servers"][0]["server_name"] == "Docs"
    assert result["servers"][0]["relevance_score"] == 0.95
    assert len(result["servers"][0]["matching_tools"]) == 1
    assert len(result["tools"]) == 1
    assert result["tools"][0]["tool_name"] == "search"


async def test_search_mixed_skips_docs_without_stable_server_key():
    service = _service_returning(
        [
            {
                "server_name": "Duplicate",
                "entity_type": MCPEntityType.TOOL,
                "relevance_score": 0.9,
                "description": "missing stable key",
                "tool_name": "send",
            }
        ]
    )

    result = await service.search_mixed(query="duplicate", entity_types=["mcp_server", "tool"], max_results=10)

    assert result["servers"] == []
    assert len(result["tools"]) == 1


async def test_search_mixed_limits_matching_tools_per_server():
    docs = [
        _tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="low", score=0.1),
        _tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="high", score=0.9),
        _tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="mid", score=0.5),
    ]
    service = _service_returning(docs)

    result = await service.search_mixed(query="email", entity_types=["mcp_server", "tool"], max_results=2)

    matching_tools = result["servers"][0]["matching_tools"]
    assert [tool["tool_name"] for tool in matching_tools] == ["high", "mid"]


async def test_search_mixed_uses_regular_search_when_rerank_disabled():
    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.asearch = AsyncMock(
        return_value=[_tool_doc(server_id="s1", server_name="Email", path="/email", tool_name="send", score=0.9)]
    )
    repo.asearch_with_rerank = AsyncMock(side_effect=AssertionError("rerank must not run when disabled"))
    service = ExternalVectorSearchService(mcp_server_repo=repo, enable_rerank=False)

    result = await service.search_mixed(query="x", entity_types=["mcp_server", "tool"], max_results=10)

    repo.asearch.assert_awaited_once()
    assert len(result["servers"]) == 1
    assert len(result["tools"]) == 1


async def test_search_mixed_swallows_runtime_repo_errors():
    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.asearch_with_rerank = AsyncMock(side_effect=RuntimeError("weaviate down"))
    service = ExternalVectorSearchService(mcp_server_repo=repo)

    result = await service.search_mixed(query="x", entity_types=["mcp_server", "tool"], max_results=10)

    assert result == {"servers": [], "tools": []}


async def test_search_mixed_does_not_swallow_mapping_errors():
    service = _service_returning([SimpleNamespace(entity_type=MCPEntityType.TOOL)])

    with pytest.raises(AttributeError):
        await service.search_mixed(query="x", entity_types=["mcp_server", "tool"], max_results=10)


async def test_search_mixed_never_builds_results_from_stale_oauth_resources():
    oauth_id, shared_id = ObjectId(), ObjectId()
    docs = [
        # The OAuth server's best match is a stale resource naming another user's file.
        _resource_doc(
            server_id=str(oauth_id),
            server_name="Drive",
            path="/drive",
            resource_name="salary",
            score=0.9,
            desc="Drive | URI: gdrive:///alice/salary.xlsx",
        ),
        _tool_doc(server_id=str(oauth_id), server_name="Drive", path="/drive", tool_name="search", score=0.4),
        _resource_doc(
            server_id=str(shared_id),
            server_name="Docs",
            path="/docs",
            resource_name="manual",
            score=0.8,
            desc="Docs | URI: file:///manual.md",
        ),
    ]
    service = _service_returning(docs)

    with _current_auth(
        [{"_id": oauth_id, "config": {"requiresOAuth": True}}, {"_id": shared_id, "config": {"apiKey": {"key": "k"}}}]
    ):
        result = await service.search_mixed(query="file", entity_types=["mcp_server", "tool"], max_results=10)

    assert "salary" not in str(result)
    servers = {s["server_name"]: s for s in result["servers"]}
    # The OAuth server is still found through its tool; its description no longer comes from the resource.
    assert set(servers) == {"Drive", "Docs"}
    assert servers["Docs"]["match_context"] == "Docs | URI: file:///manual.md"
    assert [t["tool_name"] for t in result["tools"]] == ["search"]


@pytest.mark.parametrize("rerank", [True, False])
async def test_mixed_search_filters_private_candidates_before_ranking(rerank: bool) -> None:
    from tests.unit.services.search.test_service import _matches_visibility

    server_id = str(ObjectId())
    private = _resource_doc(
        server_id=server_id, server_name="Private", path="/private", resource_name="salary", score=1.0
    )
    template = {
        "server_id": server_id,
        "server_name": "Templates",
        "path": "/templates",
        "entity_type": MCPEntityType.RESOURCE,
        "resource_uri_template": "files://{id}",
        "resource_kind": "template",
        "description": "safe template",
        "relevance_score": 0.8,
    }

    async def search(**kwargs):
        candidates = [doc for doc in [private, template] if _matches_visibility(doc, kwargs["filters"])]
        assert candidates == [template]
        return candidates[: kwargs["k"]]

    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.asearch = AsyncMock(side_effect=search)
    repo.asearch_with_rerank = AsyncMock(side_effect=search)
    service = ExternalVectorSearchService(mcp_server_repo=repo, enable_rerank=rerank)
    result = await service.search_mixed(query="files", entity_types=["mcp_server"], max_results=1)
    assert [server["server_name"] for server in result["servers"]] == ["Templates"]
    repo.prepare_resource_visibility.assert_awaited_once()


async def test_mixed_search_hides_resources_when_visibility_unprepared() -> None:
    from tests.unit.services.search.test_service import _matches_visibility

    server_id = str(ObjectId())
    tool = {
        "server_id": server_id,
        "server_name": "Docs",
        "path": "/docs",
        "entity_type": MCPEntityType.TOOL,
        "tool_name": "search",
        "description": "search docs",
        "relevance_score": 0.5,
    }
    legacy = _resource_doc(server_id=server_id, server_name="Docs", path="/docs", resource_name="salary", score=1.0)

    async def search(**kwargs):
        return [doc for doc in [legacy, tool] if _matches_visibility(doc, kwargs["filters"])]

    repo = MagicMock(spec=MCPServerRepository, db_client=MagicMock())
    repo.prepare_resource_visibility = AsyncMock(return_value=False)
    repo.asearch = AsyncMock(side_effect=search)
    service = ExternalVectorSearchService(mcp_server_repo=repo, enable_rerank=False)
    result = await service.search_mixed(query="docs", entity_types=["mcp_server", "tool"], max_results=5)
    assert "salary" not in str(result)
    assert [t["tool_name"] for t in result["tools"]] == ["search"]

"""Unit tests for per-user native MCP prompt naming and catalog loading."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from beanie import PydanticObjectId
from mcp.types import PromptArgument

from registry.mcpgw.native_prompts import build_prompt_name_map, load_prompt_name_map
from registry.services.server_service import PromptCatalogServer
from registry_pkgs.models import ResourceType


def _server(
    server_id: str,
    server_name: str,
    normalized_name: str,
    prompts: list[dict],
) -> PromptCatalogServer:
    return PromptCatalogServer(
        server_id=server_id,
        server_name=server_name,
        normalized_server_name=normalized_name,
        prompts=prompts,
    )


def test_build_prompt_name_map_is_deterministic_and_cleans_names() -> None:
    s1 = _server(
        "000000000000000000000001",
        "GitHub",
        "github",
        [
            {
                "name": "code.review",
                "description": "Review a pull request",
                "arguments": [{"name": "pr", "description": "PR number", "required": True}],
            },
            {"name": "release/notes", "description": None, "arguments": []},
        ],
    )
    s2 = _server(
        "000000000000000000000002",
        "Jira Cloud",
        "jira.cloud",
        [{"name": "triage", "description": ""}],
    )

    first = build_prompt_name_map([s2, s1])
    second = build_prompt_name_map([s1, s2])

    assert (
        list(first.keys())
        == list(second.keys())
        == [
            "github__code_review",
            "github__release_notes",
            "jira_cloud__triage",
        ]
    )

    review = first["github__code_review"]
    assert review.server_id == s1.server_id
    assert review.server_name == "GitHub"
    assert review.prompt_name == "code.review"
    assert review.prompt.name == "github__code_review"
    assert review.prompt.title == "code.review"
    assert review.prompt.description == "[GitHub] Review a pull request"
    assert review.prompt.arguments == [PromptArgument(name="pr", description="PR number", required=True)]

    assert first["github__release_notes"].prompt.description == "[GitHub]"
    assert first["github__release_notes"].prompt.arguments == []
    assert first["jira_cloud__triage"].prompt.description == "[Jira Cloud]"
    assert first["jira_cloud__triage"].prompt.arguments is None


def test_build_prompt_name_map_resolves_cross_and_same_server_collisions() -> None:
    s1 = _server(
        "000000000000000000111111",
        "GitHub A",
        "github",
        [
            {"name": "review", "description": "First"},
            {"name": "unique", "description": "No collision"},
        ],
    )
    s2 = _server(
        "000000000000000000222222",
        "GitHub B",
        "github",
        [
            {"name": "review", "description": "Second"},
            {"name": "a.b", "description": "Dot variant"},
            {"name": "a/b", "description": "Slash variant"},
        ],
    )

    result = build_prompt_name_map([s2, s1])

    assert list(result.keys()) == [
        "github__review_111111",
        "github__unique",
        "github__review_222222",
        "github__a_b_222222_1",
        "github__a_b_222222_2",
    ]
    assert result["github__a_b_222222_1"].prompt_name == "a.b"
    assert result["github__a_b_222222_2"].prompt_name == "a/b"


def test_build_prompt_name_map_logs_and_keeps_first_on_residual_collision(caplog: pytest.LogCaptureFixture) -> None:
    s1 = _server("000000000000000000111111", "S1", "srv", [{"name": "p"}])
    s2 = _server("000000000000000000222222", "S2", "srv", [{"name": "p"}])
    # Already has the exact suffixed name that s1 gets after pass 1.
    s3 = _server("000000000000000000333333", "S3", "srv", [{"name": "p_111111"}])

    with caplog.at_level("WARNING"):
        result = build_prompt_name_map([s1, s2, s3])

    assert result["srv__p_111111_0"].server_id == s1.server_id
    assert "srv__p_222222" in result
    assert any(s3.server_id in record.message for record in caplog.records)


def test_build_prompt_name_map_skips_malformed_entries_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    server = _server(
        "000000000000000000111111",
        "Broken",
        "broken",
        [
            "not-a-dict",
            None,
            {"description": "missing name"},
            {"name": 123},
            {"name": ""},
            {"name": "bad_args_type", "arguments": "not-a-list"},
            {"name": "bad_arg_item", "arguments": [{"required": True}]},
            {"name": "valid", "description": "Works", "arguments": [{"name": "topic"}]},
        ],
    )

    with caplog.at_level("WARNING"):
        result = build_prompt_name_map([server])

    assert list(result.keys()) == ["broken__valid"]
    warning_messages = [record.message for record in caplog.records]
    assert len(warning_messages) == 7
    assert all(server.server_id in msg for msg in warning_messages)


async def test_load_prompt_name_map_queries_acl_and_catalog() -> None:
    user_id = "000000000000000000000011"
    server_id = "000000000000000000000022"
    acl_service = SimpleNamespace(get_accessible_resource_ids=AsyncMock(return_value={server_id}))
    server_service = SimpleNamespace(
        list_prompt_catalog=AsyncMock(return_value=[_server(server_id, "Docs", "docs", [{"name": "summarize"}])])
    )
    context = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(acl_service=acl_service, server_service=server_service)
        )
    )

    result = await load_prompt_name_map(context, {"user_id": user_id})

    acl_service.get_accessible_resource_ids.assert_awaited_once_with(
        user_id=PydanticObjectId(user_id),
        resource_type=ResourceType.MCPSERVER.value,
    )
    server_service.list_prompt_catalog.assert_awaited_once_with([server_id])
    assert list(result.keys()) == ["docs__summarize"]

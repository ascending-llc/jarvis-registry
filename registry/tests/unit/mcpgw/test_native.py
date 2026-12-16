from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.shared.exceptions import MCPError, UrlElicitationRequiredError
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    ElicitRequestURLParams,
    GetPromptRequestParams,
    GetPromptResult,
    InputRequiredResult,
    PaginatedRequestParams,
    Prompt,
    PromptMessage,
    ReadResourceRequestParams,
    ReadResourceResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from pymongo.errors import PyMongoError

from registry.constants import McpEntryPoint
from registry.core.mcp_downstream import PromptGet
from registry.mcpgw import create_gateway_mcp_app, native
from registry.mcpgw.native_prompts import NativePromptEntry
from registry.mcpgw.tools.types import get_meta_field
from registry_pkgs.core.exceptions import InternalServerException

SERVER_ID = "abcdef01" * 3
USER_ID = "000000000000000000000099"
LINK = f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc"


def _request_ctx(*, authenticated: bool = True) -> SimpleNamespace:
    state = SimpleNamespace(user={"user_id": USER_ID}) if authenticated else SimpleNamespace()
    return SimpleNamespace(request=SimpleNamespace(state=state))


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_native_handler_registered_and_empty_lists(version: str) -> None:
    mcp = create_gateway_mcp_app(container_provider=lambda: None)
    lowlevel = mcp._lowlevel_server
    assert lowlevel.get_request_handler("resources/read").handler.func is native._read_resource
    assert lowlevel.get_request_handler("prompts/list").handler.func is native._list_prompts
    assert lowlevel.get_request_handler("prompts/get").handler.func is native._get_prompt
    capabilities = lowlevel.get_capabilities(protocol_version=version)
    assert capabilities.resources.subscribe is False
    assert capabilities.resources.list_changed is False
    assert capabilities.prompts.list_changed is False
    assert await mcp.list_resources() == []
    assert await mcp.list_resource_templates() == []


@pytest.mark.parametrize("uri", ["test://doc", LINK + "#"])
async def test_invalid_uri_precedes_pipeline(uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = AsyncMock()
    monkeypatch.setattr(native, "execute_server_operation", pipeline)
    metrics = native.ResourceAccessMetricsContext()
    monkeypatch.setattr(native, "ResourceAccessMetricsContext", lambda: metrics)
    with pytest.raises(MCPError) as caught:
        await native._read_resource(MagicMock(), ReadResourceRequestParams(uri=uri), mcp=MagicMock())
    assert caught.value.code == -32602
    assert caught.value.data == {"uri": uri}
    assert "read_resource tool with its server_id" in caught.value.message
    assert metrics.error_type == "invalid_gateway_uri"
    pipeline.assert_not_awaited()


@pytest.mark.parametrize(
    "contents",
    [[], [TextResourceContents(uri="demo://text", text="text"), BlobResourceContents(uri="demo://blob", blob="AQID")]],
)
def test_native_renderer_preserves_contents_and_merges_meta(contents: list) -> None:
    server = SimpleNamespace(id=SERVER_ID, path="/demo")
    provenance = get_meta_field(True, SERVER_ID, "/demo")
    downstream = ReadResourceResult(
        contents=contents, _meta={**dict.fromkeys(provenance, "wrong"), "app": "kept", "io.mcp/private": 1}
    )
    rendered = native._render_native_resource(downstream, server)
    assert rendered.contents == contents
    assert rendered.meta == {"app": "kept", **provenance}


@pytest.mark.parametrize(
    "classification,code",
    [
        ("server_not_found", -32602),
        ("access_denied", -32602),
        ("server_disabled", -32602),
        ("unauthenticated", -32603),
        ("acl_lookup_failed", -32603),
        ("authorization_declined", -32603),
        ("unsupported_transport", -32603),
        ("downstream_auth_changed", -32603),
        ("downstream_auth_rejected", -32603),
        ("downstream_input_required", -32603),
    ],
)
def test_classified_gateway_error(classification: str, code: int) -> None:
    result = CallToolResult(
        content=[TextContent(type="text", text=value) for value in ("first", "second")], is_error=True
    )
    error = native.gateway_error_to_mcp_error(result, classification)
    assert (error.code, error.message) == (code, "first\nsecond")


def test_gateway_error_without_text_uses_default_message() -> None:
    error = native.gateway_error_to_mcp_error(CallToolResult(content=[], is_error=True), "unauthenticated")
    assert (error.code, error.message) == (-32603, native._DEFAULT_GATEWAY_ERROR_MESSAGE)


@pytest.mark.parametrize(
    "exc,code", [(InternalServerException("gateway failed"), -32603), (MCPError(-32081, "downstream failed"), -32081)]
)
async def test_pipeline_exception(exc: Exception, code: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "execute_server_operation", AsyncMock(side_effect=exc))
    with pytest.raises(MCPError) as caught:
        await native._read_resource(MagicMock(), ReadResourceRequestParams(uri=LINK), mcp=MagicMock())
    assert caught.value.code == code
    assert caught.value.message == str(exc)


@pytest.mark.parametrize("cursor", ["next-page", ""])
async def test_list_prompts_rejects_cursor(cursor: str) -> None:
    with pytest.raises(MCPError) as caught:
        await native._list_prompts(_request_ctx(), PaginatedRequestParams(cursor=cursor), mcp=MagicMock())
    assert caught.value.code == -32602
    assert caught.value.message == "Invalid cursor"


@pytest.mark.parametrize("params", [None, PaginatedRequestParams()])
async def test_list_prompts_returns_catalog_without_next_cursor(
    params: PaginatedRequestParams | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = Prompt(name="github__review", title="review", description="[GitHub] Review PR")
    entry = NativePromptEntry(server_id=SERVER_ID, server_name="GitHub", prompt_name="review", prompt=prompt)
    loader = AsyncMock(return_value={"github__review": entry})
    monkeypatch.setattr(native, "load_prompt_name_map", loader)

    result = await native._list_prompts(_request_ctx(), params, mcp=MagicMock())

    assert result.prompts == [prompt]
    assert result.next_cursor is None
    loader.assert_awaited_once()


async def test_list_prompts_degrades_when_unauthenticated(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = AsyncMock()
    monkeypatch.setattr(native, "load_prompt_name_map", loader)

    with caplog.at_level("WARNING"):
        result = await native._list_prompts(_request_ctx(authenticated=False), None, mcp=MagicMock())

    assert result.prompts == []
    loader.assert_not_awaited()
    assert any("missing" in record.message for record in caplog.records)


@pytest.mark.parametrize("exc", [RuntimeError("acl failed"), PyMongoError("mongo failed")])
async def test_list_prompts_degrades_on_backend_error(
    exc: Exception,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native, "load_prompt_name_map", AsyncMock(side_effect=exc))

    with caplog.at_level("ERROR"):
        result = await native._list_prompts(_request_ctx(), None, mcp=MagicMock())

    assert result.prompts == []
    assert any("failed to load prompt catalog" in record.message for record in caplog.records)


def test_native_prompt_renderer_preserves_roles_rewrites_links_and_merges_meta() -> None:
    server = SimpleNamespace(id=SERVER_ID, path="/github")
    provenance = get_meta_field(True, SERVER_ID, "/github")
    original_link = ResourceLink(type="resource_link", name="doc", uri="test://doc/1")
    downstream = GetPromptResult(
        description="Prompt description",
        messages=[
            PromptMessage(role="user", content=TextContent(type="text", text="Read this")),
            PromptMessage(role="assistant", content=original_link),
        ],
        _meta={**dict.fromkeys(provenance, "wrong"), "app": "kept", "io.mcp/private": 1},
    )

    rendered = native._render_native_prompt(downstream, server)

    assert rendered.description == "Prompt description"
    assert [m.role for m in rendered.messages] == ["user", "assistant"]
    assert rendered.messages[0].content == TextContent(type="text", text="Read this")
    assert isinstance(rendered.messages[1].content, ResourceLink)
    assert rendered.messages[1].content.uri == f"jarvis://server/{SERVER_ID}/resource?uri=test%3A%2F%2Fdoc%2F1"
    assert original_link.uri == "test://doc/1"
    assert rendered.meta == {"app": "kept", **provenance}


async def test_get_prompt_missing_user_returns_internal_error() -> None:
    with pytest.raises(MCPError) as caught:
        await native._get_prompt(
            _request_ctx(authenticated=False),
            GetPromptRequestParams(name="github__review"),
            mcp=MagicMock(),
        )
    assert caught.value.code == -32603
    assert "Authentication required" in caught.value.message


@pytest.mark.parametrize("exc", [RuntimeError("acl failed"), PyMongoError("mongo failed")])
async def test_get_prompt_backend_error_returns_internal_error_without_logging_arguments(
    exc: Exception,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native, "load_prompt_name_map", AsyncMock(side_effect=exc))
    secret_arg = "super-secret-prompt-arg"

    with caplog.at_level("ERROR"), pytest.raises(MCPError) as caught:
        await native._get_prompt(
            _request_ctx(),
            GetPromptRequestParams(name="github__review", arguments={"token": secret_arg}),
            mcp=MagicMock(),
        )

    assert caught.value.code == -32603
    assert "temporarily unavailable" in caught.value.message
    assert all(secret_arg not in record.getMessage() for record in caplog.records)
    assert secret_arg not in caplog.text
    failure_logs = [r for r in caplog.records if "failed to load prompt catalog" in r.getMessage()]
    assert len(failure_logs) == 1
    assert failure_logs[0].exc_info is not None
    assert failure_logs[0].exc_info[1] is exc


async def test_get_prompt_unknown_name_returns_invalid_params_without_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native, "load_prompt_name_map", AsyncMock(return_value={}))
    pipeline = AsyncMock()
    monkeypatch.setattr(native, "execute_server_operation", pipeline)

    with pytest.raises(MCPError) as caught:
        await native._get_prompt(
            _request_ctx(),
            GetPromptRequestParams(name="github__missing"),
            mcp=MagicMock(),
        )

    assert caught.value.code == -32602
    assert "session is restarted" in caught.value.message
    pipeline.assert_not_awaited()


async def test_get_prompt_executes_pipeline_and_returns_native_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = Prompt(name="github__code_review", title="code.review", description="[GitHub]")
    entry = NativePromptEntry(server_id=SERVER_ID, server_name="GitHub", prompt_name="code.review", prompt=prompt)
    monkeypatch.setattr(native, "load_prompt_name_map", AsyncMock(return_value={"github__code_review": entry}))
    expected = GetPromptResult(messages=[PromptMessage(role="user", content=TextContent(type="text", text="ok"))])
    pipeline = AsyncMock(return_value=expected)
    monkeypatch.setattr(native, "execute_server_operation", pipeline)

    result = await native._get_prompt(
        _request_ctx(),
        GetPromptRequestParams(name="github__code_review", arguments={"pr": "42"}),
        mcp=MagicMock(),
    )

    assert result is expected
    call = pipeline.await_args
    assert call.args[1] == PromptGet("code.review", {"pr": "42"})
    assert call.args[2] == SERVER_ID
    assert call.kwargs["render"] is native._render_native_prompt
    assert call.kwargs["entry_point"] is McpEntryPoint.NATIVE


async def test_get_prompt_maps_gateway_error_and_passes_through_input_required_and_protocol_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = Prompt(name="github__review", title="review", description="[GitHub]")
    entry = NativePromptEntry(server_id=SERVER_ID, server_name="GitHub", prompt_name="review", prompt=prompt)
    monkeypatch.setattr(native, "load_prompt_name_map", AsyncMock(return_value={"github__review": entry}))

    # 1. InputRequiredResult passes through untouched.
    paused = InputRequiredResult(request_state="pending")
    monkeypatch.setattr(native, "execute_server_operation", AsyncMock(return_value=paused))
    assert (
        await native._get_prompt(_request_ctx(), GetPromptRequestParams(name="github__review"), mcp=MagicMock())
        is paused
    )

    # 2. Gateway CallToolResult maps via gateway_error_to_mcp_error.
    metrics = native.PromptGetMetricsContext(prompt_name="review")
    metrics.set_error_type("authorization_declined")
    monkeypatch.setattr(native, "PromptGetMetricsContext", lambda prompt_name: metrics)
    monkeypatch.setattr(
        native,
        "execute_server_operation",
        AsyncMock(return_value=CallToolResult(content=[TextContent(type="text", text="Declined")], isError=True)),
    )
    with pytest.raises(MCPError) as caught:
        await native._get_prompt(_request_ctx(), GetPromptRequestParams(name="github__review"), mcp=MagicMock())
    assert (caught.value.code, caught.value.message) == (-32603, "Declined")

    # 3. UrlElicitationRequiredError (-32042) and downstream MCPError propagate; McpGatewayException -> -32603.
    url_err = UrlElicitationRequiredError(
        [ElicitRequestURLParams(mode="url", elicitationId="e1", url="https://auth.example", message="Consent")]
    )
    for exc, expected_code in (
        (url_err, -32042),
        (MCPError(-32081, "downstream prompt error"), -32081),
        (InternalServerException("gateway failed"), -32603),
    ):
        monkeypatch.setattr(native, "execute_server_operation", AsyncMock(side_effect=exc))
        with pytest.raises(MCPError) as err:
            await native._get_prompt(_request_ctx(), GetPromptRequestParams(name="github__review"), mcp=MagicMock())
        assert err.value.code == expected_code

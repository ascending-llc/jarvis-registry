from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import HttpUrl
from pymongo.errors import OperationFailure, PyMongoError

from registry.api.v1.a2a.agent_routes import (
    create_agent,
    delete_agent,
    get_agent_stats,
    get_agent_wellknown_card,
    list_agents,
    refresh_agent_capabilities,
    sync_wellknown,
    update_agent,
)
from registry.auth.dependencies import get_current_user
from registry.schemas.a2a_agent_api_schemas import (
    AgentCreateRequest,
    AgentUpdateRequest,
    convert_to_detail,
    convert_to_list_item,
)
from registry.services.a2a_agent_service import A2AAgentService
from registry_pkgs.core.exceptions import (
    A2AAgentCardNotFoundException,
    A2AAgentCardParseException,
    A2AAgentCardTransportException,
    A2AAgentCardUpstreamException,
    ConcurrentModificationException,
    EmbeddingReindexInProgressException,
)
from registry_pkgs.models import PrincipalType, ResourceType
from registry_pkgs.models.a2a_agent import A2AAgent
from registry_pkgs.models.enums import RoleBits
from registry_pkgs.testing.federation_metadata import make_azure_foundry_metadata


class _RecordingTxnCtx:
    def __init__(self, commit_error: Exception | None = None):
        self.exit_exc_type: object = "unset"
        self._commit_error = commit_error

    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        self.exit_exc_type = exc_type
        if exc_type is None and self._commit_error is not None:
            raise self._commit_error  # the block succeeded but the commit itself failed
        return False  # do not suppress -> exception propagates out of the explicit transaction block


class _FakeTxnSession:
    def __init__(self, ctx: _RecordingTxnCtx):
        self._ctx = ctx

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def start_transaction(self):
        return self._ctx


class _FakeTxnClient:
    def __init__(self, session: _FakeTxnSession):
        self._session = session

    def start_session(self):
        return self._session


def _build_agent(agent_id: PydanticObjectId | None = None):
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=agent_id or PydanticObjectId(),
        path="/test-agent",
        card=SimpleNamespace(
            name="Test Agent",
            description="Agent description",
            url="https://agent.example.com",
            version="1.0.0",
            protocol_version="1.0",
            skills=[SimpleNamespace(id="skill-1", name="Skill 1", description="desc", tags=[])],
            preferred_transport="HTTP+JSON",
            capabilities={},
            security_schemes={},
            default_input_modes=["text/plain"],
            default_output_modes=["application/json"],
            provider=None,
        ),
        config=SimpleNamespace(
            title="Test Agent",
            description="Agent description",
            url="https://agent.example.com",
            type="jsonrpc",
            enabled=True,
        ),
        tags=["test"],
        federationRefId=None,
        federationMetadata=None,
        author=PydanticObjectId(),
        createdAt=now,
        updatedAt=now,
        wellKnown=SimpleNamespace(
            enabled=False,
            lastSyncAt=None,
            lastSyncStatus=None,
            lastSyncVersion=None,
        ),
    )


@pytest.fixture
def sample_user_context():
    return {
        "user_id": str(PydanticObjectId()),
        "username": "testuser",
        "scopes": ["mcp-registry-admin"],
    }


@pytest.mark.parametrize("imported", [False, True])
def test_get_agents_exposes_federation(test_client, sample_user_context, imported):
    agent = _build_agent()
    expected = None
    if imported:
        agent.federationRefId = PydanticObjectId()
        agent.federationMetadata = make_azure_foundry_metadata()
        expected = {"id": str(agent.federationRefId), "providerType": "azure_ai_foundry"}

    test_client.app.dependency_overrides[get_current_user] = lambda: sample_user_context
    container = test_client.app.state.container
    container.acl_service.get_accessible_resource_ids = AsyncMock(return_value=[str(agent.id)])
    container.acl_service.get_user_permissions_for_resource = AsyncMock(return_value=RoleBits.OWNER)
    container.acl_service.check_user_permission = AsyncMock(return_value=RoleBits.OWNER)
    container.a2a_agent_service = AsyncMock()
    container.a2a_agent_service.list_agents.return_value = [agent], 1
    container.a2a_agent_service.get_agent_by_id.return_value = agent

    listing = test_client.get("/api/v1/agents")
    detail = test_client.get(f"/api/v1/agents/{agent.id}")

    assert listing.status_code == detail.status_code == 200
    assert listing.json()["agents"][0]["federation"] == detail.json()["federation"] == expected


@pytest.mark.asyncio
async def test_list_agents_uses_injected_services(sample_user_context):
    agent = _build_agent()
    acl_service = MagicMock()
    acl_service.get_accessible_resource_ids = AsyncMock(return_value=[str(agent.id)])
    acl_service.get_user_permissions_for_resource = AsyncMock(return_value=15)

    a2a_agent_service = MagicMock()
    a2a_agent_service.list_agents = AsyncMock(return_value=([agent], 1))

    result = await list_agents(
        user_context=sample_user_context,
        query="test",
        page=1,
        per_page=20,
        acl_service=acl_service,
        a2a_agent_service=a2a_agent_service,
    )

    acl_service.get_accessible_resource_ids.assert_awaited_once()
    a2a_agent_service.list_agents.assert_awaited_once()
    # status filtering is gone; the route always calls the service with enabled_only=False
    assert a2a_agent_service.list_agents.await_args.kwargs["enabled_only"] is False
    assert result.pagination.total == 1
    assert result.agents[0].name == "Test Agent"
    # Assert config field is returned
    assert result.agents[0].config is not None
    assert result.agents[0].config.title == "Test Agent"
    assert result.agents[0].config.type == "jsonrpc"


@pytest.mark.asyncio
async def test_list_agents_maps_acl_runtime_error_to_503(sample_user_context):
    """An ACL/DB outage (RuntimeError from get_accessible_resource_ids) must surface as 503, not 500."""
    acl_service = MagicMock()
    acl_service.get_accessible_resource_ids = AsyncMock(
        side_effect=RuntimeError("Failed to fetch accessible resources")
    )

    with pytest.raises(HTTPException) as exc_info:
        await list_agents(
            user_context=sample_user_context,
            query="test",
            page=1,
            per_page=20,
            acl_service=acl_service,
            a2a_agent_service=MagicMock(),
        )

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_get_agent_stats_uses_injected_service(sample_user_context):
    a2a_agent_service = MagicMock()
    a2a_agent_service.get_stats = AsyncMock(
        return_value={
            "total_agents": 3,
            "enabled_agents": 2,
            "disabled_agents": 1,
            "by_transport": {"HTTP+JSON": 3},
            "total_skills": 5,
            "average_skills_per_agent": 1.7,
        }
    )

    result = await get_agent_stats(
        user_context=sample_user_context,
        a2a_agent_service=a2a_agent_service,
    )

    a2a_agent_service.get_stats.assert_awaited_once()
    assert result.totalAgents == 3
    assert result.totalSkills == 5


@pytest.mark.asyncio
async def test_create_agent_uses_injected_services(sample_user_context):
    agent = _build_agent()
    plan = MagicMock()
    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(return_value=(agent, plan))

    acl_service = MagicMock()
    acl_service.grant_permission = AsyncMock(return_value=MagicMock())

    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="Agent description",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        mock_session = AsyncMock()
        mock_client = MagicMock()
        mock_client.start_session.return_value.__aenter__.return_value = mock_session
        mock_session.start_transaction.return_value.__aenter__.return_value = None
        mock_get_client.return_value = mock_client

        result = await create_agent(
            data=request,
            user_context=sample_user_context,
            acl_service=acl_service,
            a2a_agent_service=a2a_agent_service,
        )

    a2a_agent_service.create_agent.assert_awaited_once_with(
        data=request,
        user_id=sample_user_context["user_id"],
        session=mock_session,
    )
    acl_service.grant_permission.assert_awaited_once()
    # The returned plan is scheduled after the transaction block.
    a2a_agent_service.schedule_vector_sync.assert_called_once_with(plan)
    call_args = acl_service.grant_permission.call_args
    assert call_args.kwargs["principal_type"] == PrincipalType.USER
    assert call_args.kwargs["resource_type"] == ResourceType.REMOTE_AGENT
    assert call_args.kwargs["perm_bits"] == RoleBits.OWNER
    assert call_args.kwargs["session"] is mock_session
    assert result.name == "Test Agent"
    # Assert config field is returned with correct values
    assert result.config is not None
    assert result.config.title == "Test Agent"
    assert result.config.description == "Agent description"
    assert result.config.type == "jsonrpc"


@pytest.mark.asyncio
async def test_create_agent_invalid_root_path_returns_400(sample_user_context):
    from fastapi import HTTPException

    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(
        side_effect=ValueError("A2A agent path must contain at least one letter or number and cannot be '/'")
    )

    acl_service = MagicMock()
    acl_service.grant_permission = AsyncMock()

    request = AgentCreateRequest(
        path="/",
        title="Root Agent",
        description="Agent description",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        mock_session = AsyncMock()
        mock_client = MagicMock()
        mock_client.start_session.return_value.__aenter__.return_value = mock_session
        mock_session.start_transaction.return_value.__aenter__.return_value = None
        mock_get_client.return_value = mock_client

        with pytest.raises(HTTPException) as exc_info:
            await create_agent(
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 400
    assert "invalid_request" in str(exc_info.value.detail)
    acl_service.grant_permission.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_agent_duplicate_path_returns_409(sample_user_context):
    from fastapi import HTTPException

    agent_id = str(PydanticObjectId())
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)

    a2a_agent_service = MagicMock()
    a2a_agent_service.update_agent = AsyncMock(
        side_effect=ValueError("An agent with path 'team-a-crm-agent' already exists. Please choose a different path.")
    )

    request = AgentUpdateRequest(path="/Team A/CRM Agent")

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        mock_session = AsyncMock()
        mock_client = MagicMock()
        mock_client.start_session.return_value.__aenter__.return_value = mock_session
        mock_session.start_transaction.return_value.__aenter__.return_value = None
        mock_get_client.return_value = mock_client

        with pytest.raises(HTTPException) as exc_info:
            await update_agent(
                agent_id=agent_id,
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 409
    assert "duplicate_entry" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_agent_invalid_root_path_returns_400(sample_user_context):
    from fastapi import HTTPException

    agent_id = str(PydanticObjectId())
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)

    a2a_agent_service = MagicMock()
    a2a_agent_service.update_agent = AsyncMock(
        side_effect=ValueError("A2A agent path must contain at least one letter or number and cannot be '/'")
    )

    request = AgentUpdateRequest(path="/")

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        mock_session = AsyncMock()
        mock_client = MagicMock()
        mock_client.start_session.return_value.__aenter__.return_value = mock_session
        mock_session.start_transaction.return_value.__aenter__.return_value = None
        mock_get_client.return_value = mock_client

        with pytest.raises(HTTPException) as exc_info:
            await update_agent(
                agent_id=agent_id,
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 400
    assert "invalid_request" in str(exc_info.value.detail)


# ==================== refresh_agent_capabilities endpoint tests ====================


@pytest.mark.asyncio
async def test_refresh_agent_capabilities_success(sample_user_context):
    """Test successful agent capabilities refresh."""

    from registry.api.v1.a2a.agent_routes import refresh_agent_capabilities
    from registry.schemas.acl_schema import ResourcePermissions

    agent_id = str(PydanticObjectId())
    mock_agent = _build_agent(PydanticObjectId(agent_id))

    mock_acl_service = MagicMock()
    mock_acl_service.check_user_permission = AsyncMock(
        return_value=ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)
    )

    mock_a2a_agent_service = MagicMock()
    mock_a2a_agent_service.refresh_agent_capabilities = AsyncMock(return_value=mock_agent)

    result = await refresh_agent_capabilities(
        agent_id=agent_id,
        user_context=sample_user_context,
        acl_service=mock_acl_service,
        a2a_agent_service=mock_a2a_agent_service,
    )

    # Verify ACL check used EDIT permission
    mock_acl_service.check_user_permission.assert_awaited_once()
    call_args = mock_acl_service.check_user_permission.call_args
    assert call_args.kwargs["required_permission"] == "EDIT"

    # Verify service was called
    mock_a2a_agent_service.refresh_agent_capabilities.assert_awaited_once_with(agent_id=agent_id)

    # Verify response
    assert result.name == "Test Agent"


@pytest.mark.asyncio
async def test_refresh_agent_capabilities_not_found():
    """Test 404 response when agent is not found."""
    from fastapi import HTTPException

    from registry.api.v1.a2a.agent_routes import refresh_agent_capabilities

    agent_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId())}

    mock_acl_service = MagicMock()
    mock_acl_service.check_user_permission = AsyncMock(return_value=MagicMock())

    mock_a2a_agent_service = MagicMock()
    mock_a2a_agent_service.refresh_agent_capabilities = AsyncMock(side_effect=ValueError("Agent not found"))

    with pytest.raises(HTTPException) as exc_info:
        await refresh_agent_capabilities(
            agent_id=agent_id,
            user_context=user_context,
            acl_service=mock_acl_service,
            a2a_agent_service=mock_a2a_agent_service,
        )

    # Verify 404 error
    assert exc_info.value.status_code == 404
    assert "resource_not_found" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_refresh_agent_capabilities_transport_error():
    """Test 503 response on network/transport error."""
    from fastapi import HTTPException

    from registry.api.v1.a2a.agent_routes import refresh_agent_capabilities
    from registry_pkgs.core.exceptions import A2AAgentCardTransportException

    agent_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId())}

    mock_acl_service = MagicMock()
    mock_acl_service.check_user_permission = AsyncMock(return_value=MagicMock())

    mock_a2a_agent_service = MagicMock()
    mock_a2a_agent_service.refresh_agent_capabilities = AsyncMock(
        side_effect=A2AAgentCardTransportException("Connection timeout")
    )

    with pytest.raises(HTTPException) as exc_info:
        await refresh_agent_capabilities(
            agent_id=agent_id,
            user_context=user_context,
            acl_service=mock_acl_service,
            a2a_agent_service=mock_a2a_agent_service,
        )

    # Verify 503 error
    assert exc_info.value.status_code == 503
    assert "service_unavailable" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_refresh_agent_capabilities_upstream_error():
    """Test 502 response on upstream service error."""
    from fastapi import HTTPException

    from registry.api.v1.a2a.agent_routes import refresh_agent_capabilities
    from registry_pkgs.core.exceptions import A2AAgentCardUpstreamException

    agent_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId())}

    mock_acl_service = MagicMock()
    mock_acl_service.check_user_permission = AsyncMock(return_value=MagicMock())

    mock_a2a_agent_service = MagicMock()
    mock_a2a_agent_service.refresh_agent_capabilities = AsyncMock(
        side_effect=A2AAgentCardUpstreamException("Upstream returned 500")
    )

    with pytest.raises(HTTPException) as exc_info:
        await refresh_agent_capabilities(
            agent_id=agent_id,
            user_context=user_context,
            acl_service=mock_acl_service,
            a2a_agent_service=mock_a2a_agent_service,
        )

    # Verify 502 error
    assert exc_info.value.status_code == 502
    assert "external_service_error" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_refresh_agent_capabilities_invalid_request():
    """Test 400 response on invalid request (agent well-known not enabled)."""
    from fastapi import HTTPException

    from registry.api.v1.a2a.agent_routes import refresh_agent_capabilities

    agent_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId())}

    mock_acl_service = MagicMock()
    mock_acl_service.check_user_permission = AsyncMock(return_value=MagicMock())

    mock_a2a_agent_service = MagicMock()
    mock_a2a_agent_service.refresh_agent_capabilities = AsyncMock(
        side_effect=ValueError("Well-known sync is not enabled for this agent")
    )

    with pytest.raises(HTTPException) as exc_info:
        await refresh_agent_capabilities(
            agent_id=agent_id,
            user_context=user_context,
            acl_service=mock_acl_service,
            a2a_agent_service=mock_a2a_agent_service,
        )

    # Verify 400 error with correct error code
    assert exc_info.value.status_code == 400
    assert "invalid_request" in str(exc_info.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [refresh_agent_capabilities, sync_wellknown])
async def test_agent_card_refresh_preserves_permission_denied(
    route: Callable[..., Awaitable[object]], sample_user_context: dict
) -> None:
    denied = HTTPException(status_code=403, detail="Forbidden")
    acl = AsyncMock()
    acl.check_user_permission.side_effect = denied
    service = MagicMock(spec=A2AAgentService)

    with pytest.raises(HTTPException) as exc_info:
        await route(
            agent_id=str(PydanticObjectId()),
            user_context=sample_user_context,
            acl_service=acl,
            a2a_agent_service=service,
        )

    assert exc_info.value is denied
    assert not service.mock_calls


@pytest.mark.asyncio
async def test_create_agent_rolls_back_when_grant_permission_fails(sample_user_context):
    """AC4: if grant_permission fails after create_agent succeeds, the failure
    propagates out of the explicit transaction boundary (rollback path), so the
    agent insert is rolled back rather than left orphaned."""
    agent = _build_agent()
    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(return_value=(agent, MagicMock()))

    acl_service = MagicMock()
    acl_service.grant_permission = AsyncMock(side_effect=RuntimeError("ACL write failed"))

    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="Agent description",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    ctx = _RecordingTxnCtx()
    fake_client = _FakeTxnClient(_FakeTxnSession(ctx))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=fake_client):
        with pytest.raises(HTTPException) as exc_info:
            await create_agent(
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 500
    a2a_agent_service.create_agent.assert_awaited_once()
    acl_service.grant_permission.assert_awaited_once()
    # Transaction context manager sees the original exception before the route maps it to HTTPException.
    assert ctx.exit_exc_type is RuntimeError
    # A failure inside the transaction must leave the vector sync unscheduled (no stale write).
    a2a_agent_service.schedule_vector_sync.assert_not_called()


@pytest.mark.asyncio
async def test_create_agent_returns_500_on_database_error(sample_user_context):
    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(side_effect=PyMongoError("connection reset"))
    acl_service = MagicMock()

    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="Agent description",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    fake_client = _FakeTxnClient(_FakeTxnSession(_RecordingTxnCtx()))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=fake_client):
        with pytest.raises(HTTPException) as exc_info:
            await create_agent(
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 500
    assert "connection reset" not in str(exc_info.value.detail)


_AGENT_CARD_ERROR_CASES = [
    (A2AAgentCardNotFoundException("Agent card not found"), 404, "resource_not_found"),
    (A2AAgentCardTransportException("Connection timeout"), 503, "service_unavailable"),
    (A2AAgentCardUpstreamException("Upstream returned 500"), 502, "external_service_error"),
    (A2AAgentCardParseException("Invalid agent card"), 502, "external_service_error"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status_code", "error_code"), _AGENT_CARD_ERROR_CASES)
async def test_create_agent_maps_agent_card_errors(sample_user_context, error, status_code, error_code):
    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(side_effect=error)
    acl_service = MagicMock()
    acl_service.grant_permission = AsyncMock()

    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="Agent description",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    fake_client = _FakeTxnClient(_FakeTxnSession(_RecordingTxnCtx()))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=fake_client):
        with pytest.raises(HTTPException) as exc_info:
            await create_agent(
                data=request,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == status_code
    assert error_code in str(exc_info.value.detail)
    assert str(error) in str(exc_info.value.detail)
    acl_service.grant_permission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status_code", "error_code"), _AGENT_CARD_ERROR_CASES)
async def test_update_agent_maps_agent_card_errors(sample_user_context, error, status_code, error_code):
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)
    a2a_agent_service = MagicMock()
    a2a_agent_service.update_agent = AsyncMock(side_effect=error)

    fake_client = _FakeTxnClient(_FakeTxnSession(_RecordingTxnCtx()))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=fake_client):
        with pytest.raises(HTTPException) as exc_info:
            await update_agent(
                agent_id=str(PydanticObjectId()),
                data=AgentUpdateRequest(url="https://new-agent.example.com"),
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == status_code
    assert error_code in str(exc_info.value.detail)
    assert str(error) in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_delete_agent_rolls_back_when_acl_cleanup_fails(sample_user_context):
    agent_id = str(PydanticObjectId())

    a2a_agent_service = MagicMock()
    a2a_agent_service.delete_agent = AsyncMock()

    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=MagicMock())
    acl_service.delete_acl_entries_for_resource = AsyncMock(side_effect=RuntimeError("ACL delete failed"))

    ctx = _RecordingTxnCtx()
    fake_client = _FakeTxnClient(_FakeTxnSession(ctx))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=fake_client):
        with pytest.raises(HTTPException) as exc_info:
            await delete_agent(
                agent_id=agent_id,
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 500
    a2a_agent_service.delete_agent.assert_awaited_once()
    acl_service.delete_acl_entries_for_resource.assert_awaited_once()
    # Transaction context manager sees the original exception before the route maps it to HTTPException.
    assert ctx.exit_exc_type is RuntimeError
    # The block never committed, so no vector delete is scheduled.
    a2a_agent_service.schedule_vector_delete.assert_not_called()


@pytest.mark.asyncio
async def test_delete_agent_route_schedules_vector_delete_after_commit(sample_user_context):
    """The route removes vectors only after the delete transaction commits, using the returned name."""
    agent_id = str(PydanticObjectId())
    a2a_agent_service = MagicMock()
    a2a_agent_service.delete_agent = AsyncMock(return_value="Agent X")
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=MagicMock())
    acl_service.delete_acl_entries_for_resource = AsyncMock(return_value=1)

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        _agent_route_mongo(mock_get_client)
        result = await delete_agent(
            agent_id=agent_id,
            user_context=sample_user_context,
            acl_service=acl_service,
            a2a_agent_service=a2a_agent_service,
        )

    assert result is None
    a2a_agent_service.schedule_vector_delete.assert_called_once_with(agent_id, "Agent X")


def test_convert_to_list_item_uses_config_enabled_without_status():
    agent = _build_agent()
    agent.config.enabled = False
    item = convert_to_list_item(agent, 15)
    assert not hasattr(item, "status")
    assert item.enabled is False


def test_convert_to_detail_uses_config_enabled_without_status():
    agent = _build_agent()
    agent.config.enabled = True
    detail = convert_to_detail(agent, 15)
    assert not hasattr(detail, "status")
    assert detail.enabled is True


def _agent_route_mongo(mock_get_client):
    mock_session = AsyncMock()
    mock_client = MagicMock()
    mock_client.start_session.return_value.__aenter__.return_value = mock_session
    mock_session.start_transaction.return_value.__aenter__.return_value = None
    mock_get_client.return_value = mock_client


@pytest.mark.asyncio
async def test_create_agent_returns_503_during_reindex(sample_user_context):

    a2a_agent_service = MagicMock()
    a2a_agent_service.create_agent = AsyncMock(side_effect=EmbeddingReindexInProgressException("reindex"))
    request = AgentCreateRequest(
        path="/gated-agent",
        title="Gated Agent",
        description="d",
        url="https://agent.example.com",
        type="jsonrpc",
    )

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        _agent_route_mongo(mock_get_client)
        with pytest.raises(HTTPException) as exc_info:
            await create_agent(
                data=request,
                user_context=sample_user_context,
                acl_service=MagicMock(),
                a2a_agent_service=a2a_agent_service,
            )

    exc = exc_info.value
    assert exc.status_code == 503
    assert exc.headers["Retry-After"] == "30"
    assert exc.detail["error"] == "reindex_in_progress"


@pytest.mark.asyncio
async def test_delete_agent_returns_503_during_reindex(sample_user_context):
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)
    a2a_agent_service = MagicMock()
    a2a_agent_service.delete_agent = AsyncMock(side_effect=EmbeddingReindexInProgressException("reindex"))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        _agent_route_mongo(mock_get_client)
        with pytest.raises(HTTPException) as exc_info:
            await delete_agent(
                agent_id=str(PydanticObjectId()),
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "reindex_in_progress"
    # delete_agent raised, so the block never committed: no vector delete is scheduled.
    a2a_agent_service.schedule_vector_delete.assert_not_called()


@pytest.mark.asyncio
async def test_update_agent_returns_503_during_reindex(sample_user_context):

    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)
    a2a_agent_service = MagicMock()
    a2a_agent_service.update_agent = AsyncMock(side_effect=EmbeddingReindexInProgressException("reindex"))

    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as mock_get_client:
        _agent_route_mongo(mock_get_client)
        with pytest.raises(HTTPException) as exc_info:
            await update_agent(
                agent_id=str(PydanticObjectId()),
                data=AgentUpdateRequest(),
                user_context=sample_user_context,
                acl_service=acl_service,
                a2a_agent_service=a2a_agent_service,
            )

    exc = exc_info.value
    assert exc.status_code == 503
    assert exc.headers["Retry-After"] == "30"
    assert exc.detail["error"] == "reindex_in_progress"


@pytest.mark.asyncio
async def test_update_agent_route_schedules_vector_sync_after_commit(sample_user_context):
    """The route schedules the returned plan's vector sync only once the transaction block has exited."""
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=15)
    plan = MagicMock()
    a2a_agent_service = MagicMock()
    a2a_agent_service.update_agent = AsyncMock(return_value=(_build_agent(), plan))

    ctx = _RecordingTxnCtx()

    def schedule(_plan):
        assert ctx.exit_exc_type is None  # the transaction already committed cleanly

    a2a_agent_service.schedule_vector_sync = MagicMock(side_effect=schedule)

    with (
        patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=_FakeTxnClient(_FakeTxnSession(ctx))),
        patch("registry.api.v1.a2a.agent_routes.convert_to_detail", return_value="ok"),
    ):
        result = await update_agent(
            agent_id=str(PydanticObjectId()),
            data=AgentUpdateRequest(),
            user_context=sample_user_context,
            acl_service=acl_service,
            a2a_agent_service=a2a_agent_service,
        )

    assert result == "ok"
    a2a_agent_service.schedule_vector_sync.assert_called_once_with(plan)


@pytest.fixture
def agent_write_client(test_client: TestClient, sample_user_context: dict) -> TestClient:
    test_client.app.dependency_overrides[get_current_user] = lambda: sample_user_context
    container = test_client.app.state.container
    container.acl_service.check_user_permission = AsyncMock(return_value=15)
    container.a2a_agent_service = MagicMock(spec=A2AAgentService)
    return test_client


_INVALID_AGENT_URLS = (
    pytest.param("ftp://agent.example.com", id="ftp"),
    pytest.param("https://example.invalid/".ljust(2084, "a"), id="2084-characters"),
)


@pytest.mark.parametrize(
    ("method", "path", "operation"),
    [
        ("POST", "/api/v1/agents", "create_agent"),
        ("PATCH", "/api/v1/agents/0123456789abcdef01234567", "update_agent"),
    ],
)
@pytest.mark.parametrize("url", _INVALID_AGENT_URLS)
def test_agent_write_rejects_invalid_url_before_service(
    agent_write_client: TestClient, method: str, path: str, operation: str, url: str
) -> None:
    service = agent_write_client.app.state.container.a2a_agent_service
    body = {"path": "agent", "title": "Agent", "type": "jsonrpc", "url": url}
    response = agent_write_client.request(method, path, json=body)

    assert response.status_code == 422
    assert response.json()["detail"].startswith("url:")
    getattr(service, operation).assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "suffix", "body", "operation"),
    [
        ("PATCH", "", {"title": "New title"}, "update_agent"),
        ("POST", "/toggle", {"enabled": True}, "toggle_agent_status"),
        ("POST", "/refresh", None, "refresh_agent_capabilities"),
        ("POST", "/wellknown", None, "sync_wellknown"),
    ],
)
def test_agent_write_routes_return_concurrent_modification(
    agent_write_client: TestClient, method: str, suffix: str, body: dict | None, operation: str
) -> None:
    service = agent_write_client.app.state.container.a2a_agent_service
    conflict = ConcurrentModificationException("The agent changed during this operation")
    getattr(service, operation).side_effect = conflict
    client = _FakeTxnClient(_FakeTxnSession(_RecordingTxnCtx()))
    with patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=client):
        response = agent_write_client.request(method, f"/api/v1/agents/{PydanticObjectId()}{suffix}", json=body)

    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "concurrent_modification", "message": str(conflict)}
    service.schedule_vector_sync.assert_not_called()


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize("transient", [True, False], ids=["labelled", "unlabelled"])
def test_agent_routes_map_commit_errors(agent_write_client: TestClient, method: str, transient: bool) -> None:
    container = agent_write_client.app.state.container
    service = container.a2a_agent_service
    service.update_agent.return_value = _build_agent(), MagicMock()
    service.delete_agent.return_value = "Agent X"
    container.acl_service.delete_acl_entries_for_resource = AsyncMock(return_value=1)
    error = OperationFailure(
        "commit failed", code=112, details={"errorLabels": ["TransientTransactionError"] if transient else []}
    )
    ctx = _RecordingTxnCtx(commit_error=error)
    with patch(
        "registry.api.v1.a2a.agent_routes.MongoDB.get_client", return_value=_FakeTxnClient(_FakeTxnSession(ctx))
    ):
        body = {"title": "New title"} if method == "PATCH" else None
        response = agent_write_client.request(method, f"/api/v1/agents/{PydanticObjectId()}", json=body)

    assert ctx.exit_exc_type is None
    assert response.status_code == (409 if transient else 500)
    assert response.json()["detail"]["error"] == ("concurrent_modification" if transient else "internal_error")
    service.schedule_vector_sync.assert_not_called()
    service.schedule_vector_delete.assert_not_called()


@pytest.mark.parametrize(
    ("route", "kwargs"),
    [
        (update_agent, {"data": AgentUpdateRequest(title="New title")}),
        (update_agent, {"data": AgentUpdateRequest(url="https://agent.example.com/updated")}),
        (delete_agent, {}),
        (refresh_agent_capabilities, {}),
        (sync_wellknown, {}),
    ],
)
@pytest.mark.parametrize("has_ref", [True, False], ids=["federation-id", "federation-metadata"])
async def test_federation_managed_agent_actions_return_conflict(route, kwargs, has_ref, sample_user_context):
    agent = _build_agent()
    agent.federationRefId = PydanticObjectId() if has_ref else None
    agent.federationMetadata = None if has_ref else make_azure_foundry_metadata()
    agent.delete = AsyncMock()
    service = A2AAgentService()
    acl = AsyncMock()
    with (
        patch("registry.api.v1.a2a.agent_routes.MongoDB.get_client") as client,
        patch.object(A2AAgent, "get", AsyncMock(return_value=agent)),
        patch("registry.services.a2a_agent_service.guarded_set") as write,
        patch.object(service, "_resolve_agent_card_with_fallback", AsyncMock()) as fetch,
    ):
        _agent_route_mongo(client)
        with pytest.raises(HTTPException) as exc:
            await route(
                agent_id=str(agent.id),
                user_context=sample_user_context,
                acl_service=acl,
                a2a_agent_service=service,
                **kwargs,
            )

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "federated_resource_read_only"
    assert agent.wellKnown.lastSyncStatus is None
    write.assert_not_awaited()
    agent.delete.assert_not_awaited()
    fetch.assert_not_awaited()
    acl.delete_acl_entries_for_resource.assert_not_awaited()


@pytest.mark.parametrize("url", _INVALID_AGENT_URLS)
def test_wellknown_probe_rejects_invalid_url_before_fetch(agent_write_client: TestClient, url: str) -> None:
    service = agent_write_client.app.state.container.a2a_agent_service
    response = agent_write_client.get("/api/v1/agents/.well-known/agent-cards", params={"url": url})

    assert response.status_code == 422
    assert response.json()["detail"].startswith("url:")
    service._fetch_agent_card_from_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_wellknown_probe_logs_exception_without_exposing_it(caplog: pytest.LogCaptureFixture) -> None:
    service = MagicMock(spec=A2AAgentService)
    service._fetch_agent_card_from_url.side_effect = RuntimeError("CANARY-SDK")
    url = "https://example.invalid/CANARY-PATH?token=CANARY-TOKEN"
    with pytest.raises(HTTPException) as exc:
        await get_agent_wellknown_card(HttpUrl(url), service)

    service._fetch_agent_card_from_url.assert_awaited_once_with(url)
    assert exc.value.status_code == 500
    assert "Traceback" in caplog.text
    assert "RuntimeError: CANARY-SDK" in caplog.text
    assert url in caplog.text
    assert "CANARY" not in str(exc.value.detail)


def test_wellknown_probe_502_omits_secret_upstream_json(test_client: TestClient) -> None:
    import socket

    from registry_pkgs.core import a2a_http, egress

    test_client.app.state.container.a2a_agent_service = A2AAgentService()
    secret_payload = {"AccessKeyId": "ASIA-CANARY", "SecretAccessKey": "CANARY"}

    def handler(request: a2a_http.Request) -> a2a_http.Response:
        return a2a_http.Response(200, json=secret_payload)

    real_async_client = a2a_http.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = a2a_http.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    async def public_addrinfo(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    with (
        patch.object(egress.anyio, "getaddrinfo", side_effect=public_addrinfo),
        patch("registry.services.a2a_agent_service.guarded_a2a_client", side_effect=make_client),
    ):
        response = test_client.get(
            "/api/v1/agents/.well-known/agent-cards",
            params={"url": "https://agent.example.com"},
        )

    assert response.status_code == 502
    assert "ASIA-CANARY" not in response.text
    assert "CANARY" not in response.text
    assert "upstream returned an invalid response" in response.text


def test_wellknown_probe_returns_400_for_blocked_address_without_ip(test_client: TestClient) -> None:
    test_client.app.state.container.a2a_agent_service = A2AAgentService()

    response = test_client.get(
        "/api/v1/agents/.well-known/agent-cards",
        params={"url": "http://10.0.0.5/"},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["message"] == "URL is not allowed: its host resolves to a blocked network address"
    assert "10.0.0.5" not in response.text


def test_wellknown_probe_500_omits_exception_text(test_client: TestClient) -> None:
    service = MagicMock(spec=A2AAgentService)
    service._fetch_agent_card_from_url = AsyncMock(side_effect=RuntimeError("CANARY-INTERNAL-500"))
    test_client.app.state.container.a2a_agent_service = service

    response = test_client.get(
        "/api/v1/agents/.well-known/agent-cards",
        params={"url": "https://agent.example.com"},
    )

    assert response.status_code == 500
    assert "CANARY-INTERNAL-500" not in response.text

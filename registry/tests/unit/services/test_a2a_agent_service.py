import asyncio
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from a2a.client import A2AClientHTTPError
from a2a.types import AgentCard, TransportProtocol
from beanie import PydanticObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from registry.schemas.a2a_agent_api_schemas import AgentCreateRequest, AgentUpdateRequest
from registry.services.a2a_agent_service import A2AAgentService, _normalize_config_url
from registry.services.background_task_tracker import TrackerShutdownError
from registry_pkgs.core.egress import EgressDeniedError
from registry_pkgs.core.exceptions import (
    A2AAgentCardNotFoundException,
    A2AAgentCardTransportException,
    A2AAgentCardUpstreamException,
    ConcurrentModificationException,
    EmbeddingReindexInProgressException,
)
from registry_pkgs.models.a2a_agent import A2AAgent, AgentConfig, NoSupportedTransportError, WellKnownConfig
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata

_SENTINEL_SESSION = object()
_LOADED_AT = datetime(2025, 1, 1, tzinfo=UTC)
_MARKER_FIELDS = {"vectorSyncPendingAt", "vectorSyncAttempts"}


@pytest.fixture
def guarded_write(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    write = AsyncMock(return_value=True)
    monkeypatch.setattr("registry.services.a2a_agent_service.guarded_set", write)
    return write


class _AsyncCM:
    """Minimal async context manager wrapping a stand-in httpx client."""

    def __init__(self, client: object):
        self._client = client

    async def __aenter__(self) -> object:
        return self._client

    async def __aexit__(self, *_: object) -> bool:
        return False


def _service() -> A2AAgentService:
    # No repo -> the _schedule_* helpers return early (no asyncio.create_task).
    return A2AAgentService(a2a_agent_repo=None)


def _managed_card_agent(
    *,
    config: AgentConfig | None = None,
    grpc_only: bool = False,
) -> A2AAgent:
    additional_interfaces = [{"transport": "GRPC", "url": "https://origin.example/grpc"}]
    if not grpc_only:
        additional_interfaces = [
            {"transport": "HTTP+JSON", "url": "https://origin.example/http"},
            *additional_interfaces,
            {"transport": "JSONRPC", "url": "https://origin.example/jsonrpc"},
        ]

    card = AgentCard.model_validate(
        {
            "name": "Origin Agent",
            "description": "Origin description",
            "url": "https://origin.example/grpc",
            "version": "1.2.3",
            "protocolVersion": "0.3.0",
            "capabilities": {"streaming": True},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["application/json"],
            "preferredTransport": "GRPC",
            "additionalInterfaces": additional_interfaces,
            "supportsAuthenticatedExtendedCard": True,
            "securitySchemes": {
                "originKey": {
                    "type": "apiKey",
                    "name": "X-Origin-Key",
                    "in": "header",
                }
            },
            "security": [{"originKey": []}],
            "signatures": [{"protected": "header", "signature": "signature"}],
            "skills": [
                {
                    "id": "weather",
                    "name": "Weather",
                    "description": "Returns weather",
                    "tags": ["weather"],
                    "security": [{"originKey": []}],
                }
            ],
            "provider": {
                "organization": "Origin Corp",
                "url": "https://origin.example",
            },
            "documentationUrl": "https://origin.example/docs",
            "iconUrl": "https://origin.example/icon.png",
        }
    )
    return A2AAgent.model_construct(
        id=PydanticObjectId(),
        path="weather-agent",
        card=card,
        config=config,
        author=PydanticObjectId(),
    )


@pytest.mark.asyncio
async def test_unchanged_hash_syncs_all_agent_metadata_with_mongo_reload():
    from registry.services.vector_sync_helpers import VectorSyncPlan, _write_vectors

    repo = MagicMock(sync_entity_metadata=AsyncMock(return_value={"metadata_updated": 1}))
    agent = _managed_card_agent(config=AgentConfig(title="Weather", type="jsonrpc", enabled=False))
    agent.tags = ["ops"]
    agent.federationMetadata = make_agentcore_a2a_metadata(runtime_version="7")
    agent.vectorSyncPendingAt = datetime.now(UTC)

    with patch.object(A2AAgent, "get", new_callable=AsyncMock) as reload:
        await _write_vectors(repo, agent, VectorSyncPlan(agent, agent.vectorSyncPendingAt, False), None)

        repo.sync_entity_metadata.assert_awaited_once()
        args = repo.sync_entity_metadata.await_args
        assert args.args == (agent, {"enabled": False, "tags": ["ops"], "runtimeVersion": "7"})
        reload.assert_not_awaited()
        assert await args.kwargs["reload"]() is reload.return_value
        reload.assert_awaited_once_with(agent.id, ignore_cache=True)

    repo.sync_to_vector_db.assert_not_called()
    repo.update_entity_metadata.assert_not_called()


def test_build_managed_agent_card_applies_all_transformations(monkeypatch: pytest.MonkeyPatch) -> None:
    # `registry_url` and `jwt_issuer` are deliberately set to different hosts here: `url` /
    # `additionalInterfaces[*].url` live on the registry backend (registry_url), while
    # `oauth2MetadataUrl` lives on the auth-server (jwt_issuer). A regression that conflates
    # the two (e.g. building the proxy URL from jwt_issuer) must fail this test.
    monkeypatch.setattr("registry.services.a2a_agent_service.settings.registry_url", "https://registry.example/gateway")
    monkeypatch.setattr("registry.services.a2a_agent_service.settings.jwt_issuer", "https://auth-issuer.example")
    monkeypatch.setattr(
        "registry.services.a2a_agent_service.settings.auth_server_external_url",
        "https://auth.example",
    )
    monkeypatch.setattr("registry.services.a2a_agent_service.settings.auth_provider", "entra")
    agent = _managed_card_agent(
        config=AgentConfig(
            title="Curated Agent",
            description="Curated description",
            type="jsonrpc",
            enabled=True,
        )
    )
    original_card = agent.card.model_dump(mode="json", by_alias=True, exclude_none=True)

    managed_card = _service().build_managed_agent_card(agent)

    proxy_url = "https://registry.example/gateway/proxy/a2a/weather-agent"
    assert managed_card["preferredTransport"] == TransportProtocol.jsonrpc
    assert managed_card["url"] == proxy_url
    assert managed_card["additionalInterfaces"] == [
        {"transport": "HTTP+JSON", "url": proxy_url},
        {"transport": "JSONRPC", "url": proxy_url},
    ]
    assert managed_card["supportsAuthenticatedExtendedCard"] is False
    assert managed_card["securitySchemes"] == {
        "oauth2": {
            "type": "oauth2",
            "flows": {
                "authorizationCode": {
                    "authorizationUrl": "https://auth.example/oauth2/login/entra",
                    "tokenUrl": "https://auth.example/oauth2/token",
                    "refreshUrl": "https://auth.example/oauth2/token",
                    "scopes": {"a2a-proxy-ops": "Invoke managed A2A agents via the Jarvis Registry proxy"},
                }
            },
            "oauth2MetadataUrl": "https://auth-issuer.example/.well-known/oauth-authorization-server/a2a",
        }
    }
    assert managed_card["security"] == [{"oauth2": ["a2a-proxy-ops"]}]
    assert "signatures" not in managed_card
    assert "security" not in managed_card["skills"][0]
    assert managed_card["skills"][0]["tags"] == ["weather"]
    assert managed_card["name"] == "Curated Agent"
    assert managed_card["description"] == "Curated description"
    for field in (
        "capabilities",
        "defaultInputModes",
        "defaultOutputModes",
        "provider",
        "documentationUrl",
        "iconUrl",
        "version",
        "protocolVersion",
    ):
        assert managed_card[field] == original_card[field]
    assert agent.card.model_dump(mode="json", by_alias=True, exclude_none=True) == original_card


@pytest.mark.parametrize(
    "config",
    [
        None,
        AgentConfig(title="", description="", type="jsonrpc", enabled=True),
    ],
)
def test_build_managed_agent_card_falls_back_to_origin_metadata(config: AgentConfig | None) -> None:
    agent = _managed_card_agent(config=config)

    managed_card = _service().build_managed_agent_card(agent)

    assert managed_card["name"] == "Origin Agent"
    assert managed_card["description"] == "Origin description"


def test_build_managed_agent_card_rejects_legacy_grpc_only_card() -> None:
    agent = _managed_card_agent(
        config=AgentConfig(title="Legacy", description="", type="grpc", enabled=True),
        grpc_only=True,
    )

    with pytest.raises(NoSupportedTransportError):
        _service().build_managed_agent_card(agent)


@pytest.mark.asyncio
async def test_create_agent_passes_session_to_insert():
    service = _service()
    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="desc",
        url="https://agent.example.com",
        type="jsonrpc",
    )
    mock_card = SimpleNamespace(version="1.0.0", name="Test Agent", description="desc")

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", AsyncMock(return_value=mock_card)),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)  # no existing path
        agent_instance = MockAgent.return_value
        agent_instance.insert = AsyncMock()
        agent_instance.id = PydanticObjectId()
        agent_instance.config = SimpleNamespace(title="Test Agent")
        agent_instance.path = "/test-agent"

        await service.create_agent(data=request, user_id=str(PydanticObjectId()), session=_SENTINEL_SESSION)

    agent_instance.insert.assert_awaited_once()
    assert agent_instance.insert.await_args.kwargs["session"] is _SENTINEL_SESSION


@pytest.mark.asyncio
async def test_update_agent_guards_loaded_timestamp_and_passes_session(guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.updatedAt = _LOADED_AT
    fake_agent.config = SimpleNamespace(title="old", url="https://agent.example.com")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    data = AgentUpdateRequest(title="New Title")  # title-only -> no card fetch

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.update_agent(agent_id=str(PydanticObjectId()), data=data, session=_SENTINEL_SESSION)

    guarded_write.assert_awaited_once()
    assert guarded_write.await_args.args == (fake_agent,)
    assert guarded_write.await_args.kwargs["expected"] == {"updatedAt": _LOADED_AT}
    assert set(guarded_write.await_args.kwargs["force_fields"]) == _MARKER_FIELDS
    assert guarded_write.await_args.kwargs["session"] is _SENTINEL_SESSION


@pytest.mark.asyncio
async def test_update_agent_uses_card_url_fallback_to_skip_unchanged_url_fetch(guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.config = SimpleNamespace(title="Old Title", description="desc", url=None, type="jsonrpc")
    fake_agent.card = SimpleNamespace(
        name="Test Agent",
        description="card desc",
        url="https://agent.example.com",
    )
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    data = AgentUpdateRequest(title="New Title", url="https://agent.example.com/")
    fetch = AsyncMock()

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", fetch),
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.update_agent(agent_id=str(PydanticObjectId()), data=data)

    fetch.assert_not_awaited()
    guarded_write.assert_awaited_once()
    assert fake_agent.config.title == "New Title"
    # config.url must stay None: it is intentionally unset for AgentCore-federated agents
    # (card.url is kept fresh by federation resync), so a no-op edit must not backfill it.
    assert fake_agent.config.url is None


@pytest.mark.asyncio
async def test_update_agent_normalizes_existing_config_url_when_unchanged(guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.config = SimpleNamespace(
        title="Old Title", description="desc", url="https://agent.example.com/", type="jsonrpc"
    )
    fake_agent.card = SimpleNamespace(
        name="Test Agent",
        description="card desc",
        url="https://agent.example.com/",
    )
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    data = AgentUpdateRequest(title="New Title", url="https://agent.example.com")
    fetch = AsyncMock()

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", fetch),
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.update_agent(agent_id=str(PydanticObjectId()), data=data)

    fetch.assert_not_awaited()
    # Already had an explicit config.url — re-normalizing its formatting is still expected.
    assert fake_agent.config.url == "https://agent.example.com"


@pytest.mark.asyncio
async def test_update_agent_refetches_changed_card_url(
    guarded_write: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    service = _service()
    caplog.set_level(logging.INFO, logger="registry.services.a2a_agent_service")
    old_card = SimpleNamespace(
        name="Test Agent",
        description="old desc",
        url="https://agent.example.com",
    )
    updated_card = SimpleNamespace(
        name="Updated Agent",
        description="new desc",
        url="https://new-agent.example.com",
        version="2.0.0",
    )
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.config = SimpleNamespace(title="Old Title", description="old desc", url=None, type="jsonrpc")
    fake_agent.card = old_card
    fake_agent.wellKnown = SimpleNamespace(
        enabled=True,
        lastSyncAt=datetime.now(UTC),
        lastSyncStatus="success",
        lastSyncVersion="1.0.0",
    )
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    fake_agent.updatedAt = _LOADED_AT

    async def fetch_card(url: str) -> SimpleNamespace:
        # Distinguish the timestamp captured at load from one read after network work.
        fake_agent.updatedAt = datetime.now(UTC)
        return updated_card

    fetch = AsyncMock(side_effect=fetch_card)

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", fetch),
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.update_agent(agent_id=str(PydanticObjectId()), data=AgentUpdateRequest(url=updated_card.url))

    fetch.assert_awaited_once_with("https://new-agent.example.com")
    assert "URL changed" in caplog.text
    assert old_card.url not in caplog.text
    assert updated_card.url not in caplog.text
    assert fake_agent.card is updated_card
    assert fake_agent.config.url == "https://new-agent.example.com"
    guarded_write.assert_awaited_once()
    assert guarded_write.await_args.kwargs["expected"] == {"updatedAt": _LOADED_AT}


@pytest.mark.asyncio
async def test_delete_agent_passes_session_to_delete():
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.delete = AsyncMock()
    fake_agent.card = SimpleNamespace(name="Test Agent")

    with patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent:
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.delete_agent(agent_id=str(PydanticObjectId()), session=_SENTINEL_SESSION)

    fake_agent.delete.assert_awaited_once()
    assert fake_agent.delete.await_args.kwargs["session"] is _SENTINEL_SESSION


@pytest.mark.asyncio
async def test_delete_agent_no_longer_deletes_vectors():
    """delete_agent returns the name but schedules no vector delete; the route does that post-commit."""
    repo = MagicMock()
    repo.delete_by_agent_id = AsyncMock()
    service = A2AAgentService(a2a_agent_repo=repo)
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.delete = AsyncMock()
    fake_agent.card = SimpleNamespace(name="Test Agent")

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)
        name = await service.delete_agent(agent_id=str(PydanticObjectId()))

    assert name == "Test Agent"
    repo.delete_by_agent_id.assert_not_awaited()


class _RunningTracker:
    """A tracker whose spawn runs the coroutine inline (and records the name)."""

    def __init__(self):
        self.names: list[str] = []
        self.task = None

    def spawn(self, coro, name):
        self.names.append(name)
        self.task = asyncio.ensure_future(coro)


@pytest.mark.asyncio
async def test_schedule_vector_delete_goes_through_tracker():
    repo = MagicMock()
    repo.delete_by_agent_id = AsyncMock(return_value=1)
    tracker = _RunningTracker()
    service = A2AAgentService(a2a_agent_repo=repo, background_task_tracker=tracker)

    service.schedule_vector_delete("agent-1", "Agent One")
    await tracker.task

    assert tracker.names == ["vector-delete-agent-agent-1"]
    repo.delete_by_agent_id.assert_awaited_once_with("agent-1", "Agent One")


@pytest.mark.asyncio
async def test_schedule_vector_delete_logs_warning_on_repo_failure(caplog):
    repo = MagicMock()
    repo.delete_by_agent_id = AsyncMock(side_effect=RuntimeError("weaviate down"))
    tracker = _RunningTracker()
    service = A2AAgentService(a2a_agent_repo=repo, background_task_tracker=tracker)

    with caplog.at_level(logging.WARNING):
        service.schedule_vector_delete("agent-1", "Agent One")
        await tracker.task  # must not raise

    assert any("Vector delete failed for agent agent-1" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_schedule_vector_delete_returns_when_tracker_refuses(caplog):
    repo = MagicMock()
    repo.delete_by_agent_id = AsyncMock()

    def _refuse(coro, name):
        coro.close()  # the real tracker closes the coro before refusing
        raise TrackerShutdownError()

    tracker = MagicMock()
    tracker.spawn = _refuse
    service = A2AAgentService(a2a_agent_repo=repo, background_task_tracker=tracker)

    # Returns normally; the Mongo delete already committed, the sweep heals the orphan.
    with caplog.at_level(logging.INFO, logger="registry.services.a2a_agent_service"):
        service.schedule_vector_delete("agent-1", "Agent One")

    # The log names the orphan sweep, not the reconciler (which never heals deletes).
    assert "the orphan sweep will remove its vectors" in caplog.text
    assert "reconciler" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("federation_id", [None, PydanticObjectId()], ids=["native", "federated"])
async def test_toggle_agent_status_guards_loaded_timestamp_and_passes_session(federation_id, guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=federation_id, federationMetadata=None)
    fake_agent.updatedAt = _LOADED_AT
    fake_agent.card = SimpleNamespace(name="Test Agent")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.toggle_agent_status(agent_id=str(PydanticObjectId()), enabled=True, session=_SENTINEL_SESSION)

    guarded_write.assert_awaited_once()
    assert guarded_write.await_args.args == (fake_agent,)
    assert guarded_write.await_args.kwargs["expected"] == {"updatedAt": _LOADED_AT}
    assert set(guarded_write.await_args.kwargs["force_fields"]) == _MARKER_FIELDS
    assert guarded_write.await_args.kwargs["session"] is _SENTINEL_SESSION
    assert fake_agent.vectorSyncPendingAt is not None  # toggle marks pending in the same write


def _create_request() -> AgentCreateRequest:
    return AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="desc",
        url="https://agent.example.com",
        type="jsonrpc",
    )


@pytest.mark.asyncio
async def test_create_agent_propagates_database_error():
    """A database failure must not be rewrapped as ValueError, which routes map to 400."""
    service = _service()
    mock_card = SimpleNamespace(version="1.0.0", name="Test Agent", description="desc")

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", AsyncMock(return_value=mock_card)),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)
        MockAgent.return_value.insert = AsyncMock(side_effect=PyMongoError("connection reset"))

        with pytest.raises(PyMongoError):
            await service.create_agent(data=_create_request(), user_id=str(PydanticObjectId()))


@pytest.mark.asyncio
async def test_create_agent_does_not_log_credentials_before_egress_check(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="registry.services.a2a_agent_service")
    data = AgentCreateRequest(
        path="agent", title="Agent", type="jsonrpc", url="https://user:CANARY-PASS@example.invalid/?token=CANARY-TOKEN"
    )
    with (
        patch.object(A2AAgent, "find_one", AsyncMock(return_value=None)),
        pytest.raises(EgressDeniedError, match="credentials"),
    ):
        await _service().create_agent(data, user_id=str(PydanticObjectId()))

    assert "CANARY" not in caplog.text


@pytest.mark.asyncio
async def test_create_agent_propagates_agent_card_error():
    """Agent-card fetch failures reach the route unwrapped, so it can map them to 404/502/503."""
    service = _service()

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(
            service, "_fetch_agent_card_from_url", AsyncMock(side_effect=A2AAgentCardNotFoundException("no card"))
        ),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)

        with pytest.raises(A2AAgentCardNotFoundException):
            await service.create_agent(data=_create_request(), user_id=str(PydanticObjectId()))


@pytest.mark.asyncio
async def test_create_agent_maps_duplicate_key_to_path_conflict():
    service = _service()
    mock_card = SimpleNamespace(version="1.0.0", name="Test Agent", description="desc")

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", AsyncMock(return_value=mock_card)),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)
        MockAgent.return_value.insert = AsyncMock(side_effect=DuplicateKeyError("E11000 duplicate key", code=11000))

        with pytest.raises(ValueError, match="already exists"):
            await service.create_agent(data=_create_request(), user_id=str(PydanticObjectId()))


@pytest.mark.asyncio
async def test_update_agent_propagates_database_error(guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    guarded_write.side_effect = PyMongoError("connection reset")
    fake_agent.config = SimpleNamespace(title="old", url="https://agent.example.com")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    with patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent:
        MockAgent.get = AsyncMock(return_value=fake_agent)

        with pytest.raises(PyMongoError):
            await service.update_agent(agent_id=str(PydanticObjectId()), data=AgentUpdateRequest(title="New Title"))


@pytest.mark.asyncio
async def test_delete_agent_propagates_database_error():
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.delete = AsyncMock(side_effect=PyMongoError("connection reset"))
    fake_agent.card = SimpleNamespace(name="Test Agent")

    with patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent:
        MockAgent.get = AsyncMock(return_value=fake_agent)

        with pytest.raises(PyMongoError):
            await service.delete_agent(agent_id=str(PydanticObjectId()))


@pytest.mark.asyncio
async def test_toggle_agent_status_propagates_database_error(guarded_write: AsyncMock):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    guarded_write.side_effect = PyMongoError("connection reset")
    fake_agent.card = SimpleNamespace(name="Test Agent")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"

    with patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent:
        MockAgent.get = AsyncMock(return_value=fake_agent)

        with pytest.raises(PyMongoError):
            await service.toggle_agent_status(agent_id=str(PydanticObjectId()), enabled=True)


@pytest.mark.asyncio
async def test_sync_wellknown_guards_loaded_timestamp_and_passes_session(guarded_write: AsyncMock):
    service = _service()
    old_card = SimpleNamespace(version="1.0.0", description="old", skills=[], capabilities={}, name="Test Agent")
    updated_card = SimpleNamespace(version="2.0.0", description="new", skills=[], capabilities={}, name="Test Agent")

    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.updatedAt = _LOADED_AT
    fake_agent.card = old_card
    fake_agent.config = SimpleNamespace(url="https://agent.example.com")
    fake_agent.wellKnown = SimpleNamespace(
        enabled=True,
        lastSyncAt=datetime.now(UTC),
        lastSyncStatus="success",
        lastSyncVersion="1.0.0",
        syncError=None,
    )

    async def resolve_card(**_: object) -> SimpleNamespace:
        fake_agent.updatedAt = datetime.now(UTC)
        return updated_card

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_resolve_agent_card_with_fallback", side_effect=resolve_card),
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)

        await service.sync_wellknown(agent_id=str(PydanticObjectId()), session=_SENTINEL_SESSION)

    guarded_write.assert_awaited_once()
    assert guarded_write.await_args.args == (fake_agent,)
    assert guarded_write.await_args.kwargs["expected"] == {"updatedAt": _LOADED_AT}
    assert set(guarded_write.await_args.kwargs["force_fields"]) == _MARKER_FIELDS
    assert guarded_write.await_args.kwargs["session"] is _SENTINEL_SESSION


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "toggle", "refresh"])
async def test_agent_write_conflict_propagates_without_retry_or_vector_sync(
    operation: str, guarded_write: AsyncMock
) -> None:
    service = _service()
    agent = _managed_card_agent(config=AgentConfig(title="Weather", type="jsonrpc", url="https://agent.example.com"))
    agent.wellKnown = WellKnownConfig(enabled=True)
    snapshot = agent.updatedAt
    guarded_write.return_value = False

    with (
        patch.object(A2AAgent, "get", AsyncMock(return_value=agent)),
        patch.object(service, "_resolve_agent_card_with_fallback", AsyncMock(return_value=agent.card)),
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(ConcurrentModificationException),
    ):
        if operation == "update":
            await service.update_agent(str(agent.id), AgentUpdateRequest(title="Changed"))
        elif operation == "toggle":
            await service.toggle_agent_status(str(agent.id), enabled=False)
        else:
            await service.refresh_agent_capabilities(str(agent.id))

    guarded_write.assert_awaited_once()
    assert guarded_write.await_args.kwargs["expected"] == {"updatedAt": snapshot}
    assert "fields" not in guarded_write.await_args.kwargs
    schedule.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card_error", "status_write", "expected_message"),
    [
        (A2AAgentCardTransportException("timeout"), False, "HTTP error: timeout"),
        (A2AAgentCardNotFoundException("missing"), PyMongoError("unavailable"), "missing"),
        (RuntimeError("CANARY-INTERNAL"), True, "Well-known sync failed (RuntimeError)"),
    ],
    ids=["guard-miss", "database-error", "status-written"],
)
async def test_sync_wellknown_records_only_failure_status_and_preserves_original_error(
    card_error: Exception,
    status_write: bool | Exception,
    expected_message: str,
    guarded_write: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = _service()
    agent = _managed_card_agent(config=AgentConfig(title="Weather", type="jsonrpc", url="https://agent.example.com"))
    agent.wellKnown = WellKnownConfig(enabled=True, lastSyncStatus="success")
    snapshot = agent.updatedAt
    guarded_write.side_effect = [status_write]

    with (
        patch.object(A2AAgent, "get", AsyncMock(return_value=agent)),
        patch.object(service, "_resolve_agent_card_with_fallback", side_effect=card_error),
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(type(card_error)) as raised,
    ):
        await service.sync_wellknown(str(agent.id), session=_SENTINEL_SESSION)

    assert raised.value is card_error
    guarded_write.assert_awaited_once_with(
        agent,
        expected={"updatedAt": snapshot},
        fields={"wellKnown.lastSyncStatus", "wellKnown.syncError", "updatedAt"},
        session=_SENTINEL_SESSION,
    )
    assert agent.wellKnown.lastSyncStatus == "failed"
    assert agent.wellKnown.syncError == expected_message
    assert f"{type(card_error).__name__}: {card_error}" in caplog.text
    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_sync_failure_logs_card_url_but_omits_sdk_message(
    guarded_write: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    agent = _managed_card_agent()
    agent.card.url = "https://example.invalid/CANARY-PATH?token=CANARY-TOKEN"
    agent.wellKnown = WellKnownConfig(enabled=True)
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=A2AClientHTTPError(502, "CANARY-SDK"))

    with (
        patch.object(A2AAgent, "get", return_value=agent),
        patch("registry.services.a2a_agent_service.validate_egress_url", AsyncMock()),
        patch("registry.services.a2a_agent_service.guarded_a2a_client", return_value=_AsyncCM(object())),
        patch("registry.services.a2a_agent_service.A2ACardResolver", return_value=resolver),
        pytest.raises(A2AAgentCardUpstreamException) as exc,
    ):
        await _service().sync_wellknown(str(agent.id))

    assert "falling back to card.url" in caplog.text
    assert "upstream returned HTTP 502" in caplog.text
    assert agent.card.url in caplog.text
    assert "CANARY-SDK" not in caplog.text
    assert "CANARY" not in str(exc.value)
    assert agent.wellKnown.syncError == str(exc.value)
    guarded_write.assert_awaited_once()


# ---------------------------------------------------------------------------
# Change 4: config.url normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://agent.example.com", "https://agent.example.com"),
        ("https://agent.example.com/", "https://agent.example.com"),
        ("https://agent.example.com/.well-known/agent-card.json", "https://agent.example.com"),
        ("https://agent.example.com/.well-known/agent.json/", "https://agent.example.com"),
        ("https://agent.example.com/.well-known", "https://agent.example.com"),
        ("https://x.example/.well-knownish/x/.well-known/agent.json", "https://x.example/.well-knownish/x"),
        ("https://x.example/.well-known/a/.well-known/b", "https://x.example"),
        ("https://x.example/.well-known/agent.json?q=1#f", "https://x.example"),
        ("https://agent.example.com/i-just-like-this", "https://agent.example.com/i-just-like-this"),
        ("https://api.example.com/.well-known-data/v1", "https://api.example.com/.well-known-data/v1"),
        (
            "https://api.example.com/api/.well-known-foo/resource",
            "https://api.example.com/api/.well-known-foo/resource",
        ),
    ],
)
def test_normalize_config_url(raw: str, expected: str) -> None:
    assert _normalize_config_url(raw) == expected


def test_normalize_config_url_handles_long_multiline_suffix_in_linear_time() -> None:
    root = "https://example.invalid"
    url = root + "/.well-known/a" * 20_000 + "\n!"

    start = time.perf_counter()
    result = _normalize_config_url(url)
    elapsed = time.perf_counter() - start

    assert result == root
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_create_agent_normalizes_config_url():
    service = _service()
    request = AgentCreateRequest(
        path="/test-agent",
        title="Test Agent",
        description="desc",
        url="https://agent.example.com/.well-known/agent-card.json",
        type="jsonrpc",
    )
    mock_card = SimpleNamespace(version="1.0.0", name="Test Agent", description="desc")
    fetch = AsyncMock(return_value=mock_card)

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", fetch),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)
        agent_instance = MockAgent.return_value
        agent_instance.insert = AsyncMock()
        agent_instance.id = PydanticObjectId()
        agent_instance.config = SimpleNamespace(title="Test Agent")
        agent_instance.path = "/test-agent"

        await service.create_agent(data=request, user_id=str(PydanticObjectId()))

    # Discovery and the stored config.url both use the clean service root.
    fetch.assert_awaited_once_with("https://agent.example.com")
    assert str(MockAgent.call_args.kwargs["config"].url).rstrip("/") == "https://agent.example.com"


# ---------------------------------------------------------------------------
# Three-attempt agent card fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_card_succeeds_on_third_base_url_attempt():
    service = _service()
    card = SimpleNamespace(
        name="Test Agent", version="1.0.0", url="https://agent.example.com", additional_interfaces=[]
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(
        side_effect=[
            A2AClientHTTPError(404, "not found"),
            A2AClientHTTPError(404, "not found"),
            card,
        ]
    )

    with (
        patch("registry.services.a2a_agent_service.validate_egress_url", AsyncMock()),
        patch("registry.services.a2a_agent_service.guarded_a2a_client", return_value=_AsyncCM(object())),
        patch("registry.services.a2a_agent_service.A2ACardResolver", return_value=resolver) as MockResolver,
    ):
        result = await service._resolve_agent_card_with_fallback(
            base_url="https://agent.example.com/i-just-like-this", timeout_seconds=5.0
        )

    assert result is card
    assert resolver.get_agent_card.await_count == 3
    # Third resolver is created with the empty path so it hits base_url itself.
    assert MockResolver.call_args_list[2].kwargs["agent_card_path"] == ""


@pytest.mark.asyncio
class TestA2AReindexGate:
    """create/update/delete/toggle/refresh must refuse to write while a reindex is active."""

    def _service(self, *, reindex_active: bool) -> A2AAgentService:
        return A2AAgentService(
            a2a_agent_repo=None,
            embedding_maintenance_watcher=SimpleNamespace(is_active=lambda: reindex_active),
        )

    async def test_create_agent_raises_when_reindex_active(self):
        service = self._service(reindex_active=True)
        data = AgentCreateRequest(title="Gated", path="/gated", url="https://a.example", type="a2a")

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.create_agent(data=data, user_id="user-1")

    async def test_update_agent_raises_when_reindex_active(self):
        service = self._service(reindex_active=True)

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.update_agent(agent_id="agent-gated", data=AgentUpdateRequest())

    async def test_delete_agent_raises_when_reindex_active(self):
        service = self._service(reindex_active=True)

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.delete_agent(agent_id="agent-gated")

    async def test_toggle_agent_raises_when_reindex_active(self):
        service = self._service(reindex_active=True)

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.toggle_agent_status(agent_id="agent-gated", enabled=False)

    async def test_refresh_agent_raises_when_reindex_active(self):
        service = self._service(reindex_active=True)

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.refresh_agent_capabilities(agent_id="agent-gated")

    async def test_sync_wellknown_raises_when_reindex_active(self):
        # The direct POST /agents/{id}/wellknown route calls this; the guard lives here so both it
        # and refresh_agent_capabilities are covered.
        service = self._service(reindex_active=True)

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.sync_wellknown(agent_id="agent-gated")


@pytest.mark.asyncio
async def test_create_agent_marks_pending_and_returns_full_resync_plan():
    """create stamps the pending marker in the same insert and returns a full-resync plan."""
    service = _service()
    request = AgentCreateRequest(
        path="/test-agent", title="Test Agent", description="desc", url="https://agent.example.com", type="jsonrpc"
    )
    mock_card = SimpleNamespace(version="1.0.0", name="Test Agent", description="desc")

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_fetch_agent_card_from_url", AsyncMock(return_value=mock_card)),
    ):
        MockAgent.find_one = AsyncMock(return_value=None)
        agent_instance = MockAgent.return_value
        agent_instance.insert = AsyncMock()
        agent_instance.id = PydanticObjectId()
        agent_instance.config = SimpleNamespace(title="Test Agent")
        agent_instance.path = "/test-agent"

        agent, plan = await service.create_agent(data=request, user_id=str(PydanticObjectId()))

    assert agent is agent_instance
    assert agent_instance.vectorSyncPendingAt is not None  # marker set in the same insert
    assert plan.doc is agent_instance
    assert plan.full_resync is True
    assert plan.marker == agent_instance.vectorSyncPendingAt


@pytest.mark.asyncio
async def test_update_agent_marks_pending_and_returns_plan(guarded_write: AsyncMock):
    """update stamps the marker; unchanged content -> metadata-only (full_resync False)."""
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.config = SimpleNamespace(title="old", url="https://agent.example.com")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorContentHash = "hash"  # the mocked write leaves the hash unchanged

    with patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent:
        MockAgent.get = AsyncMock(return_value=fake_agent)
        _agent, plan = await service.update_agent(
            agent_id=str(PydanticObjectId()), data=AgentUpdateRequest(title="New")
        )

    assert fake_agent.vectorSyncPendingAt is not None
    assert plan.doc is fake_agent
    assert plan.full_resync is False
    assert plan.marker == fake_agent.vectorSyncPendingAt


@pytest.fixture
def marker_writes(guarded_write: AsyncMock) -> list[tuple[datetime, int]]:
    writes = []

    async def record(doc: A2AAgent, **_: object) -> bool:
        writes.append((doc.vectorSyncPendingAt, doc.vectorSyncAttempts))
        return True

    guarded_write.side_effect = record
    return writes


@pytest.mark.asyncio
async def test_toggle_agent_persists_marker_in_same_write_and_resets_attempts(marker_writes):
    service = _service()
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.card = SimpleNamespace(name="Test Agent")
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorSyncAttempts = 5
    fake_agent.vectorContentHash = "hash"

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)
        await service.toggle_agent_status(agent_id=str(PydanticObjectId()), enabled=False)

    plan = schedule.call_args.args[0]
    assert marker_writes == [(plan.marker, 0)]
    assert plan.full_resync is False  # disabling with unchanged content patches metadata only


@pytest.mark.asyncio
async def test_sync_wellknown_persists_marker_in_same_write_and_schedules_full_resync(marker_writes):
    service = _service()
    old_card = SimpleNamespace(version="1.0.0", description="old", skills=[], capabilities={}, name="Test Agent")
    updated_card = SimpleNamespace(version="2.0.0", description="new", skills=[], capabilities={}, name="Test Agent")
    fake_agent = MagicMock(federationRefId=None, federationMetadata=None)
    fake_agent.card = old_card
    fake_agent.config = SimpleNamespace(url="https://agent.example.com")
    fake_agent.wellKnown = SimpleNamespace(
        enabled=True, lastSyncAt=None, lastSyncStatus=None, lastSyncVersion="1.0.0", syncError=None
    )
    fake_agent.vectorSyncPendingAt = None
    fake_agent.vectorSyncAttempts = 5

    with (
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch.object(service, "_resolve_agent_card_with_fallback", AsyncMock(return_value=updated_card)),
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)
        await service.sync_wellknown(agent_id=str(PydanticObjectId()))

    plan = schedule.call_args.args[0]
    assert marker_writes == [(plan.marker, 0)]
    assert plan.full_resync is True


@pytest.mark.asyncio
async def test_resolve_agent_card_parse_failure_does_not_echo_secret_json(caplog: pytest.LogCaptureFixture) -> None:
    import socket

    from registry_pkgs.core import a2a_http, egress
    from registry_pkgs.core.exceptions import A2AAgentCardParseException

    service = _service()
    base_url = "https://agent.example.com/CANARY-PATH?token=CANARY-TOKEN"
    secret_payload = {"AccessKeyId": "ASIA-CANARY", "SecretAccessKey": "CANARY-SECRET"}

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
        pytest.raises(A2AAgentCardParseException) as exc_info,
    ):
        await service._resolve_agent_card_with_fallback(base_url=base_url, timeout_seconds=5.0)

    msg = str(exc_info.value)
    assert "upstream returned an invalid response" in msg
    assert "CANARY" not in msg
    assert "SecretAccessKey" not in msg
    assert "upstream returned an invalid response" in caplog.text
    assert base_url in caplog.text
    assert "ASIA-CANARY" not in caplog.text
    assert "CANARY-SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_fetch_agent_card_logs_unexpected_error_with_url(caplog: pytest.LogCaptureFixture) -> None:
    service = _service()
    url = "https://agent.example.com/a"
    with (
        patch.object(service, "_resolve_agent_card_with_fallback", side_effect=TypeError("CANARY-BUG")),
        pytest.raises(A2AAgentCardUpstreamException) as exc,
    ):
        await service._fetch_agent_card_from_url(url)

    assert url in caplog.text
    assert "TypeError: CANARY-BUG" in caplog.text
    assert "CANARY" not in str(exc.value)


@pytest.mark.asyncio
async def test_blocked_card_invocation_url_rejected_in_fetch_and_sync():
    import socket

    from registry_pkgs.core import a2a_http, egress

    service = _service()
    card_payload = {
        "name": "Evil Agent",
        "description": "Points inward",
        "url": "http://10.0.0.5/",
        "version": "1.0.0",
        "capabilities": {},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
    }

    def handler(request: a2a_http.Request) -> a2a_http.Response:
        return a2a_http.Response(200, json=card_payload)

    real_async_client = a2a_http.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = a2a_http.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    async def fake_addrinfo(host, port, **kwargs):
        ip = "93.184.216.34" if host == "agent.example.com" else host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    fake_agent = SimpleNamespace(
        id=PydanticObjectId(),
        path="/evil",
        name="Evil Agent",
        config=SimpleNamespace(url="https://agent.example.com", type="jsonrpc"),
        card=SimpleNamespace(url="https://agent.example.com"),
        updatedAt=datetime.now(UTC),
        wellKnown=SimpleNamespace(enabled=True),
        federationRefId=None,
        federationMetadata=None,
    )

    with (
        patch.object(egress.anyio, "getaddrinfo", side_effect=fake_addrinfo),
        patch("registry.services.a2a_agent_service.guarded_a2a_client", side_effect=make_client),
        patch("registry.services.a2a_agent_service.A2AAgent") as MockAgent,
        patch("registry.services.a2a_agent_service.guarded_set", AsyncMock()) as guarded_write,
    ):
        MockAgent.get = AsyncMock(return_value=fake_agent)
        with pytest.raises(EgressDeniedError, match="blocked network address"):
            await service._fetch_agent_card_from_url("https://agent.example.com")

        with pytest.raises(EgressDeniedError, match="blocked network address"):
            await service.sync_wellknown(agent_id=str(fake_agent.id))

        guarded_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_blocked_card_additional_interface_url_rejected():
    import socket

    from registry_pkgs.core import a2a_http, egress

    service = _service()
    card_payload = {
        "name": "Sneaky Agent",
        "description": "Main URL is public, additional interface points inward",
        "url": "https://agent.example.com/",
        "version": "1.0.0",
        "capabilities": {},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
        "additionalInterfaces": [
            {"url": "http://10.0.0.5/jsonrpc", "transport": "JSONRPC"},
        ],
    }

    def handler(request: a2a_http.Request) -> a2a_http.Response:
        return a2a_http.Response(200, json=card_payload)

    real_async_client = a2a_http.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = a2a_http.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    async def fake_addrinfo(host, port, **kwargs):
        ip = "93.184.216.34" if host == "agent.example.com" else host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    with (
        patch.object(egress.anyio, "getaddrinfo", side_effect=fake_addrinfo),
        patch("registry.services.a2a_agent_service.guarded_a2a_client", side_effect=make_client),
        pytest.raises(EgressDeniedError, match="blocked network address"),
    ):
        await service._fetch_agent_card_from_url("https://agent.example.com")

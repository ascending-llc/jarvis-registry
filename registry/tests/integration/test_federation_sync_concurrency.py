"""Real MongoDB races while federation sync applies an existing resource update."""

import os
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from a2a.types import AgentCard
from beanie import PydanticObjectId, init_beanie
from pymongo import AsyncMongoClient

from registry.services.federation_sync_service import (
    FederationSyncMutationResult,
    FederationSyncPlan,
    FederationSyncService,
)
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.models import A2AAgent, ExtendedMCPServer, ResourceType
from registry_pkgs.models.a2a_agent import AgentConfig
from registry_pkgs.models.enums import FederationProviderType
from registry_pkgs.models.federation import Federation
from registry_pkgs.models.federation_sync_job import FederationApplySummary, FederationSyncJob
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata, make_agentcore_mcp_metadata

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest_asyncio.fixture(params=["mcp", "a2a"])
async def resource(request: pytest.FixtureRequest) -> AsyncIterator[ExtendedMCPServer | A2AAgent]:
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to run the federation update races")
    name = f"federation_update_test_{uuid4().hex}"
    async with AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000) as client:
        try:
            await init_beanie(
                database=client[name], document_models=[Federation, FederationSyncJob, ExtendedMCPServer, A2AAgent]
            )
            author, federation_id = PydanticObjectId(), PydanticObjectId()
            if request.param == "mcp":
                doc = ExtendedMCPServer(
                    serverName="race",
                    normalizedServerName="race",
                    config={"enabled": True},
                    author=author,
                    federationRefId=federation_id,
                    federationMetadata=make_agentcore_mcp_metadata(),
                )
            else:
                card = AgentCard(
                    name="Race agent",
                    description="Test agent",
                    url="https://agent.example.test",
                    version="1",
                    capabilities={},
                    defaultInputModes=["text/plain"],
                    defaultOutputModes=["text/plain"],
                    skills=[],
                )
                doc = A2AAgent(
                    path="race-agent",
                    card=card,
                    config=AgentConfig(title=card.name, type="jsonrpc", enabled=True),
                    author=author,
                    federationRefId=federation_id,
                    federationMetadata=make_agentcore_a2a_metadata(),
                )
            await doc.insert()
            loaded = await type(doc).get(doc.id)
            assert loaded is not None
            yield loaded
        finally:
            await client.drop_database(name)


@pytest.fixture
def service() -> FederationSyncService:
    return FederationSyncService(
        federation_crud_service=Mock(),
        federation_job_service=Mock(),
        mcp_server_repo=Mock(),
        a2a_agent_repo=Mock(),
        acl_service=Mock(),
        user_service=Mock(),
        azure_client_cache=Mock(),
    )


def _update_plan(
    resource: ExtendedMCPServer | A2AAgent, discovered: ExtendedMCPServer | A2AAgent
) -> FederationSyncPlan:
    is_mcp = isinstance(resource, ExtendedMCPServer)
    plan = FederationSyncPlan(
        summary=FederationApplySummary(updatedMcpServers=int(is_mcp), updatedAgents=int(not is_mcp)),
        federation_id=resource.federationRefId,
        provider_type=FederationProviderType.AWS_AGENTCORE,
        discovered_mcp_count=int(is_mcp),
        discovered_a2a_count=int(not is_mcp),
    )
    updates = plan.mcp_updates if is_mcp else plan.a2a_updates
    updates.append((resource, discovered, resource.federationMetadata.runtimeArn))
    return plan


@pytest.mark.parametrize("race", ["retry-succeeds", "both-conflict", "delete-before-first", "delete-before-retry"])
async def test_apply_update_race(
    resource: ExtendedMCPServer | A2AAgent, race: str, service: FederationSyncService
) -> None:
    is_mcp = isinstance(resource, ExtendedMCPServer)
    arn = resource.federationMetadata.runtimeArn
    discovered = resource.model_copy(deep=True)
    discovered.federationMetadata.runtimeVersion = "2"
    plan = _update_plan(resource, discovered)
    mutation = FederationSyncMutationResult(summary=plan.summary)
    acl_targets = []
    collection = resource.get_pymongo_collection()
    query = {"_id": resource.id}
    loaded_at = resource.updatedAt
    attempts = 0
    competitor = None

    async def compete_then_write(doc: ExtendedMCPServer | A2AAgent, **kwargs: Any) -> bool:
        nonlocal attempts, competitor
        attempts += 1
        if race == "delete-before-first" or (attempts == 2 and race == "delete-before-retry"):
            assert (await collection.delete_one(query)).deleted_count == 1
        elif attempts == 1 or race == "both-conflict":
            # Cross a BSON millisecond deterministically, including on the second attempt.
            fields = {"config.enabled": False, "updatedAt": loaded_at + timedelta(seconds=attempts)}
            assert (await collection.update_one(query, {"$set": fields})).modified_count == 1
            competitor = await collection.find_one(query)
        return await guarded_set(doc, **kwargs)

    with patch("registry.services.federation_sync_service.guarded_set", side_effect=compete_then_write):
        await service._apply_update_phase(plan, mutation, acl_targets)

    updated = race == "retry-succeeds"
    deleted = race in ("delete-before-first", "delete-before-retry")
    assert attempts == (1 if race == "delete-before-first" else 2)
    expected_counter = "updated" if updated else "conflictSkipped"
    counter_suffix = "McpServers" if is_mcp else "Agents"
    assert plan.summary == FederationApplySummary(**{f"{expected_counter}{counter_suffix}": 1})
    assert mutation.changed_mcp_runtime_arns == ({arn} if updated and is_mcp else set())
    assert mutation.changed_a2a_runtime_arns == ({arn} if updated and not is_mcp else set())
    resource_type = ResourceType.MCPSERVER if is_mcp else ResourceType.REMOTE_AGENT
    assert acl_targets == ([] if deleted else [(resource_type, resource.id)])
    stored = await collection.find_one(query)
    if deleted:
        assert stored is None
        assert await collection.count_documents({}) == 0
    elif updated:
        assert stored["config"]["enabled"] is False
        assert stored["federationMetadata"]["runtimeVersion"] == "2"
        assert stored["vectorSyncPendingAt"] is not None
        assert stored["vectorSyncAttempts"] == 0
    else:
        assert stored == competitor


@pytest.mark.parametrize("resource", ["a2a"], indirect=True)
async def test_legacy_agent_keeps_discovered_disable_after_recovery(
    resource: A2AAgent, service: FederationSyncService
) -> None:
    collection = A2AAgent.get_pymongo_collection()
    query = {"_id": resource.id}
    await collection.update_one(query, {"$unset": {"config.enabled": ""}, "$set": {"config.legacyOption": "keep"}})

    for version, status, discovered_enabled in [("2", "STOPPED", False), ("3", "READY", True)]:
        loaded = await A2AAgent.get(resource.id)
        discovered = loaded.model_copy(deep=True)
        discovered.federationMetadata.runtimeVersion = version
        discovered.federationMetadata.runtimeStatus = status
        discovered.config.enabled = discovered_enabled
        plan = _update_plan(loaded, discovered)
        mutation = FederationSyncMutationResult(summary=plan.summary)
        await service._apply_update_phase(plan, mutation, [])

        stored = await collection.find_one(query)
        assert stored["federationMetadata"]["runtimeVersion"] == version
        assert stored["config"]["enabled"] is False
        assert stored["config"]["legacyOption"] == "keep"

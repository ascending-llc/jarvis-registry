from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from a2a.types import AgentCard
from azure.ai.projects.models import AgentEndpointProtocol
from beanie import PydanticObjectId

from registry.core.config import settings
from registry.services.federation.azure_foundry_discovery import AzureFoundryDiscoveryClient
from registry_pkgs.federation.azure_foundry_auth import AzureFoundryAuthService
from registry_pkgs.models import A2AAgent
from registry_pkgs.models.a2a_agent import AgentConfig, WellKnownConfig
from registry_pkgs.models.federation import AzureAiFoundryProviderConfig
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata

PROJECT_ENDPOINT = "https://acc.services.ai.azure.com/api/projects/p"
AUTHOR_ID = PydanticObjectId()


def _provider_config(**overrides) -> AzureAiFoundryProviderConfig:
    defaults = {
        "projectEndpoint": PROJECT_ENDPOINT,
        "tenantId": "tenant",
        "clientId": "client",
        "clientSecret": "plain-secret",
    }
    defaults.update(overrides)
    return AzureAiFoundryProviderConfig(**defaults)


def _agent_summary(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _agent_detail(
    name: str,
    *,
    a2a: bool = True,
    version: str = "3",
    status: str = "active",
    description: str = "",
    skills: list[dict] | None = None,
    metadata: dict | None = None,
) -> SimpleNamespace:
    # Use real AgentEndpointProtocol enum members (as the SDK returns), not raw
    # strings — str(member) is "AgentEndpointProtocol.A2A", so this guards the
    # value-based detection in _is_a2a_enabled.
    protocols = (
        [AgentEndpointProtocol.RESPONSES, AgentEndpointProtocol.A2A] if a2a else [AgentEndpointProtocol.RESPONSES]
    )
    endpoint = SimpleNamespace(
        protocols=protocols,
        authorization_schemes=[{"type": "Entra"}],
    )
    latest = {
        "id": f"{name}:{version}",
        "version": version,
        "description": description,
        "status": status,
        "agent_guid": "guid-" + name,
        "created_at": 1,
        "metadata": dict(metadata or {}),
    }
    versions = SimpleNamespace(latest=latest)
    # Azure's embedded agent_card skills omit required A2A fields like `tags`;
    # default to that shape so transform must tolerate it.
    card_skills = skills if skills is not None else [{"id": "qa", "name": "QA", "description": "x"}]
    card = {"version": "1.0", "description": description or f"desc {name}", "skills": card_skills}
    return SimpleNamespace(
        name=name,
        versions=versions,
        agent_endpoint=endpoint,
        agent_card=card,
    )


class _FakeAgents:
    def __init__(self, summaries: list, details_map: dict, list_error: Exception | None = None):
        self._summaries = summaries
        self._details_map = details_map
        self._list_error = list_error

    def list(self):
        if self._list_error is not None:
            raise self._list_error

        async def _iter():
            for item in self._summaries:
                yield item

        return _iter()

    async def get(self, name: str):
        result = self._details_map[name]
        if isinstance(result, Exception):
            raise result
        return result


class _FakeProjectClient:
    def __init__(self, agents: _FakeAgents):
        self.agents = agents

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None


def _patch_project(agents: _FakeAgents):
    return patch(
        "registry.services.federation.azure_foundry_discovery.AIProjectClient",
        return_value=_FakeProjectClient(agents),
    )


def _patch_httpx():
    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    return patch(
        "registry.services.federation.azure_foundry_discovery.a2a_http.AsyncClient",
        return_value=fake_client,
    )


@pytest.mark.asyncio
async def test_fetch_agent_details_respects_configured_concurrency(monkeypatch):
    in_flight = 0
    peak_in_flight = 0
    two_started = asyncio.Event()
    release = asyncio.Event()

    async def _get(name: str):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        if in_flight == 2:
            two_started.set()
        await release.wait()
        in_flight -= 1
        return name

    monkeypatch.setattr(settings, "azure_foundry_discovery_max_concurrency", 2)
    project = SimpleNamespace(agents=SimpleNamespace(get=_get))
    task = asyncio.create_task(AzureFoundryDiscoveryClient()._fetch_agent_details(project, ["a", "b", "c"]))
    await asyncio.wait_for(two_started.wait(), timeout=1)

    assert peak_in_flight == 2
    release.set()
    assert await task == (["a", "b", "c"], [])


def _make_auth_stub() -> AzureFoundryAuthService:
    # Facade over a mock cache — the discovery client passes this straight to AIProjectClient
    # as its credential (get_token only); it no longer calls auth.credential().
    cache = MagicMock()
    cache.build_headers = AsyncMock(return_value={"Authorization": "Bearer tok"})
    return AzureFoundryAuthService(PydanticObjectId(), cache)


@pytest.mark.asyncio
async def test_discover_validates_stored_endpoint_before_using_credentials():
    auth = AsyncMock(spec=AzureFoundryAuthService)
    with (
        patch("registry.services.federation.azure_foundry_discovery.AIProjectClient") as project,
        pytest.raises(ValueError, match="providerConfig.projectEndpoint"),
    ):
        await AzureFoundryDiscoveryClient().discover_a2a_agents(
            provider_config=_provider_config(projectEndpoint="https://example.test/api/projects/p"),
            auth=auth,
            author_id=AUTHOR_ID,
        )
    project.assert_not_called()
    auth.get_token.assert_not_awaited()
    auth.build_headers.assert_not_awaited()


@pytest.mark.asyncio
async def test_discover_passes_facade_directly_as_aiproject_credential():
    agents_fake = _FakeAgents(summaries=[], details_map={})
    auth = _make_auth_stub()
    ai_project = patch(
        "registry.services.federation.azure_foundry_discovery.AIProjectClient",
        return_value=_FakeProjectClient(agents_fake),
    )
    with ai_project as project_cls, _patch_httpx():
        agents, skipped = await AzureFoundryDiscoveryClient().discover_a2a_agents(
            provider_config=_provider_config(),
            auth=auth,
            author_id=AUTHOR_ID,
        )
    assert agents == []
    assert skipped == []
    assert project_cls.call_args.kwargs["credential"] is auth  # facade passed directly, no .credential()


def _make_fake_agent_card(card_data: dict, registry_fields: dict) -> SimpleNamespace:
    """Stand-in for A2AAgent that bypasses Beanie Document machinery."""
    card_attrs = dict(card_data)
    # Convert preferredTransport (alias) into preferred_transport so discovery
    # post-enrichment behaviour can read it from the fake card.
    preferred = card_attrs.get("preferredTransport") or card_attrs.get("preferred_transport") or "JSONRPC"
    card = SimpleNamespace(
        name=card_attrs.get("name"),
        description=card_attrs.get("description"),
        version=card_attrs.get("version", "0"),
        preferred_transport=preferred,
        additional_interfaces=None,
        model_dump=lambda **_: dict(card_attrs),
    )

    well_known_field = registry_fields.get("wellKnown")
    if isinstance(well_known_field, WellKnownConfig):
        well_known = well_known_field
    elif isinstance(well_known_field, dict):
        well_known = WellKnownConfig(**well_known_field)
    else:
        well_known = None

    config_field = registry_fields.get("config")
    config = config_field if isinstance(config_field, AgentConfig) else None

    fake = SimpleNamespace(
        path=registry_fields.get("path") or "/" + (card_attrs.get("name") or "x"),
        card=card,
        config=config,
        author=registry_fields.get("author"),
        tags=registry_fields.get("tags", []),
        registeredBy=registry_fields.get("registeredBy"),
        registeredAt=registry_fields.get("registeredAt"),
        wellKnown=well_known,
        federationRefId=registry_fields.get("federationRefId"),
        federationMetadata=registry_fields.get("federationMetadata"),
    )
    return fake


@pytest.fixture
def fake_a2a_agent_factory(monkeypatch):
    def _from_a2a_agent_card(*, card_data, path, **registry_fields):
        return _make_fake_agent_card(card_data, {**registry_fields, "path": path})

    monkeypatch.setattr(A2AAgent, "from_a2a_agent_card", staticmethod(_from_a2a_agent_card))
    yield


def _fake_card_payload(name: str, *, transport: str = "JSONRPC") -> SimpleNamespace:
    payload = {
        "name": name,
        "description": "remote",
        "url": "ignored-url",
        "version": "1.0",
        "protocolVersion": "0.3",
        "preferredTransport": transport,
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [],
    }
    return SimpleNamespace(model_dump=lambda **_: dict(payload))


class _SdkEndpointModel(dict):
    @property
    def authorization_schemes(self):
        return dict.get(self, "authorization_schemes")


def _sdk_agent_detail(name: str, *, protocols: list[str]) -> SimpleNamespace:
    detail = _agent_detail(name, a2a=True)
    detail.agent_endpoint = _SdkEndpointModel(
        {
            "protocols": protocols,
            "authorization_schemes": [{"type": "Entra"}],
        }
    )
    return detail


class TestIsA2aEnabled:
    def test_attribute_based_protocols(self):
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(_agent_detail("a", a2a=True)) is True
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(_agent_detail("a", a2a=False)) is False

    def test_dict_backed_sdk_model_without_protocols_attribute(self):
        detail = _sdk_agent_detail("a", protocols=["a2a", "responses"])
        assert getattr(detail.agent_endpoint, "protocols", None) is None  # precondition
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is True

    def test_dict_backed_sdk_model_without_a2a(self):
        detail = _sdk_agent_detail("a", protocols=["responses"])
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is False

    def test_missing_endpoint(self):
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(SimpleNamespace(name="a")) is False

    def test_endpoint_without_protocols_anywhere(self):
        detail = _agent_detail("a", a2a=True)
        detail.agent_endpoint = _SdkEndpointModel({"authorization_schemes": []})
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is False

    def test_mapping_backed_non_dict_sdk_model(self):
        """SDK models are MutableMapping subclasses, not necessarily dict subclasses."""
        from collections.abc import Mapping

        class _MappingModel(Mapping):
            def __init__(self, data):
                self._data = data

            def __getitem__(self, key):
                return self._data[key]

            def __iter__(self):
                return iter(self._data)

            def __len__(self):
                return len(self._data)

        detail = _agent_detail("a", a2a=True)
        detail.agent_endpoint = _MappingModel({"protocols": ["a2a"]})
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is True

    def test_non_mapping_object_with_get_method_is_not_treated_as_mapping(self):
        class _HttpishClient:
            def get(self, url, timeout=30):  # non-mapping `get` semantics
                raise AssertionError("must not be called")

        detail = _agent_detail("a", a2a=True)
        detail.agent_endpoint = _HttpishClient()
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is False

    def test_string_protocols_value_is_not_split_into_characters(self):
        detail = _agent_detail("a", a2a=True)
        detail.agent_endpoint = _SdkEndpointModel({"protocols": "a2a"})
        assert AzureFoundryDiscoveryClient._is_a2a_enabled(detail) is True


@pytest.mark.asyncio
async def test_discover_includes_agents_from_dict_backed_sdk_models(fake_a2a_agent_factory):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("echo-a2a")],
        details_map={"echo-a2a": _sdk_agent_detail("echo-a2a", protocols=["a2a", "responses"])},
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("echo-a2a"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert [a.federationMetadata.agentName for a in result] == ["echo-a2a"]
    assert skipped == []


@pytest.mark.asyncio
async def test_discover_reports_agent_detail_fetch_failures_for_stale_delete_protection(
    fake_a2a_agent_factory,
    caplog,
):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("available"), _agent_summary("temporarily-unavailable")],
        details_map={
            "available": _agent_detail("available", a2a=True),
            "temporarily-unavailable": RuntimeError("transient Azure failure"),
        },
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("available"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        result, skipped = await AzureFoundryDiscoveryClient().discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert [agent.federationMetadata.agentName for agent in result] == ["available"]
    assert skipped == [{"runtimeArn": "temporarily-unavailable", "reason": "agent_fetch_failed"}]
    assert "agents.get(temporarily-unavailable) failed: transient Azure failure" in caplog.text


@pytest.mark.asyncio
async def test_discover_preserves_skipped_failures_when_no_agent_details_are_available():
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("temporarily-unavailable")],
        details_map={"temporarily-unavailable": RuntimeError("transient Azure failure")},
    )

    with _patch_project(agents_fake):
        result, skipped = await AzureFoundryDiscoveryClient().discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert result == []
    assert skipped == [{"runtimeArn": "temporarily-unavailable", "reason": "agent_fetch_failed"}]


@pytest.mark.asyncio
async def test_discover_filters_to_a2a_enabled_agents_only(fake_a2a_agent_factory):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("with-a2a"), _agent_summary("without-a2a")],
        details_map={
            "with-a2a": _agent_detail("with-a2a", a2a=True, version="3"),
            "without-a2a": _agent_detail("without-a2a", a2a=False),
        },
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("with-a2a"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert skipped == []
    assert len(result) == 1
    agent = result[0]
    assert agent.federationMetadata.agentName == "with-a2a"
    assert agent.federationMetadata.runtimeArn == "with-a2a"  # D2 mirror
    assert agent.federationMetadata.agentVersion == "3"
    assert agent.wellKnown.lastSyncStatus == "success"
    assert agent.path == "/with-a2a"
    assert agent.federationMetadata.enrichmentError is None


@pytest.mark.asyncio
async def test_discover_routes_card_interfaces_to_the_a2a_endpoint(monkeypatch):
    def _from_a2a_agent_card(*, card_data, path, **registry_fields):
        fake = _make_fake_agent_card(card_data, {**registry_fields, "path": path})
        fake.card = AgentCard.model_validate(card_data)
        return fake

    monkeypatch.setattr(A2AAgent, "from_a2a_agent_card", staticmethod(_from_a2a_agent_card))
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("with-a2a")],
        details_map={"with-a2a": _agent_detail("with-a2a", a2a=True, version="3")},
    )
    served_card = _fake_card_payload("with-a2a").model_dump() | {
        "url": "http://127.0.0.1:8088/",
        "capabilities": {},
        "additionalInterfaces": [
            {"url": "http://127.0.0.1:8088/", "transport": "JSONRPC"},
            {"url": "http://127.0.0.1:8088/rest", "transport": "HTTP+JSON"},
        ],
    }
    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=SimpleNamespace(model_dump=lambda **_: dict(served_card)))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch("registry.services.federation.azure_foundry_discovery.A2ACardResolver", return_value=resolver),
    ):
        result, _ = await AzureFoundryDiscoveryClient().discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    card = result[0].card
    endpoint = "https://acc.services.ai.azure.com/api/projects/p/agents/with-a2a/endpoint/protocols/a2a"
    assert str(card.url) == endpoint
    assert [(i.url, i.transport) for i in card.additional_interfaces] == [
        (endpoint, "JSONRPC"),
        (endpoint, "HTTP+JSON"),
    ]


@pytest.mark.asyncio
async def test_discover_marks_enrichment_failure_when_card_fetch_fails(fake_a2a_agent_factory):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("a")],
        details_map={"a": _agent_detail("a", a2a=True)},
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(side_effect=RuntimeError("boom"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert skipped == []
    assert len(result) == 1
    agent = result[0]
    assert agent.federationMetadata.enrichmentError.startswith("a2a enrichment failed")
    assert agent.wellKnown.lastSyncStatus == "failed"


def test_mark_enrichment_failure_sets_error_on_federation_metadata_base():
    metadata = make_agentcore_a2a_metadata()
    agent = SimpleNamespace(
        federationMetadata=metadata,
        wellKnown=WellKnownConfig(enabled=True),
    )

    AzureFoundryDiscoveryClient._mark_enrichment_failure(agent, "invalid Azure Foundry federation metadata")

    assert agent.wellKnown.lastSyncStatus == "failed"
    assert agent.wellKnown.syncError == "invalid Azure Foundry federation metadata"
    assert metadata.enrichmentError == "a2a enrichment failed: invalid Azure Foundry federation metadata"


@pytest.mark.asyncio
async def test_discover_raises_with_recognised_prefix_when_list_fails():
    agents_fake = _FakeAgents(
        summaries=[],
        details_map={},
        list_error=RuntimeError("forbidden"),
    )

    with _patch_project(agents_fake):
        client = AzureFoundryDiscoveryClient()
        with pytest.raises(RuntimeError, match="Failed to list Azure AI Foundry agents"):
            await client.discover_a2a_agents(
                provider_config=_provider_config(),
                auth=_make_auth_stub(),
                author_id=AUTHOR_ID,
            )


@pytest.mark.asyncio
async def test_agent_names_bypass_list_call(fake_a2a_agent_factory):
    agents_fake = _FakeAgents(
        summaries=[],  # list() would yield nothing
        details_map={"explicit": _agent_detail("explicit", a2a=True)},
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("explicit"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(agentNames=["explicit"]),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert [a.federationMetadata.agentName for a in result] == ["explicit"]
    assert skipped == []


@pytest.mark.asyncio
async def test_discover_applies_metadata_filter(fake_a2a_agent_factory):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("keep"), _agent_summary("drop")],
        details_map={
            "keep": _agent_detail("keep", a2a=True, metadata={"env": "prod"}),
            "drop": _agent_detail("drop", a2a=True, metadata={"env": "dev"}),
        },
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("keep"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(metadataFilter={"env": "prod"}),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert [a.federationMetadata.agentName for a in result] == ["keep"]
    assert skipped == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version_status, expected_enabled",
    [
        ("active", True),
        ("inactive", False),
        ("draft", False),
    ],
)
async def test_config_enabled_reflects_foundry_version_status(fake_a2a_agent_factory, version_status, expected_enabled):
    agents_fake = _FakeAgents(
        summaries=[_agent_summary("agent")],
        details_map={"agent": _agent_detail("agent", a2a=True, status=version_status)},
    )

    resolver = MagicMock()
    resolver.get_agent_card = AsyncMock(return_value=_fake_card_payload("agent"))

    with (
        _patch_project(agents_fake),
        _patch_httpx(),
        patch(
            "registry.services.federation.azure_foundry_discovery.A2ACardResolver",
            return_value=resolver,
        ),
    ):
        client = AzureFoundryDiscoveryClient()
        result, skipped = await client.discover_a2a_agents(
            provider_config=_provider_config(),
            auth=_make_auth_stub(),
            author_id=AUTHOR_ID,
        )

    assert skipped == []
    assert len(result) == 1
    assert result[0].config.enabled is expected_enabled

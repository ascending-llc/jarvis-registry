from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from a2a.client import A2ACardResolver
from azure.ai.projects.aio import AIProjectClient
from beanie import PydanticObjectId

from registry_pkgs.core import a2a_http
from registry_pkgs.core.egress import internal_a2a_client
from registry_pkgs.federation.azure_foundry_auth import AzureFoundryAuthService
from registry_pkgs.federation.provider_endpoints import validate_foundry_project_endpoint
from registry_pkgs.models import A2AAgent
from registry_pkgs.models.a2a_agent import (
    TRANSPORT_JSONRPC,
    AgentConfig,
    pin_interface_urls,
)
from registry_pkgs.models.enums import FederationProviderType
from registry_pkgs.models.federation import AzureAiFoundryProviderConfig
from registry_pkgs.models.federation_metadata import AzureFoundryFederationMetadata

from ...core.config import settings
from ...utils.concurrency import run_bounded

logger = logging.getLogger(__name__)


A2A_PROTOCOL_VALUE = "a2a"
AGENT_CARD_PATH = "agentCard/v0.3"
PROVIDER_TAGS = ["azure", "foundry", "a2a", "federated"]


class AzureFoundryDiscoveryClient:
    """Discover A2A-enabled Foundry agents and project them onto A2AAgent.

    Discovery is read-only — never mutates Mongo state (dry-run reuses this path).
    """

    async def discover_a2a_agents(
        self,
        *,
        provider_config: AzureAiFoundryProviderConfig,
        auth: AzureFoundryAuthService,
        author_id: PydanticObjectId,
    ) -> tuple[list[A2AAgent], list[dict[str, Any]]]:
        project_endpoint = validate_foundry_project_endpoint(provider_config.projectEndpoint or "")

        async with AIProjectClient(endpoint=project_endpoint, credential=auth) as project:
            names = await self._collect_agent_names(project, provider_config)
            details, skipped = await self._fetch_agent_details(project, names)

        a2a_details = [detail for detail in details if self._is_a2a_enabled(detail)]
        if not a2a_details:
            logger.info(
                "Azure AI Foundry discovery: project=%s listed=%d a2a_enabled=0",
                project_endpoint,
                len(details),
            )
            return [], skipped

        filter_kv = dict(provider_config.metadataFilter or {})
        if filter_kv:
            a2a_details = [d for d in a2a_details if self._matches_metadata_filter(d, filter_kv)]

        logger.info(
            "Azure AI Foundry discovery: project=%s listed=%d a2a_enabled=%d after_metadata_filter=%d",
            project_endpoint,
            len(details),
            sum(1 for d in details if self._is_a2a_enabled(d)),
            len(a2a_details),
        )

        agents = [
            self._transform_to_a2a_agent(
                detail=detail,
                project_endpoint=project_endpoint,
                author_id=author_id,
            )
            for detail in a2a_details
        ]

        # Enrich with the full agentCard/v0.3 (parallel; failures kept per-agent).
        headers = await auth.build_headers()
        async with internal_a2a_client(headers=headers, timeout=a2a_http.Timeout(60.0)) as http_client:
            outcomes = await run_bounded(
                agents,
                lambda agent: self._enrich_agent_card(agent, http_client),
                limit=settings.azure_foundry_discovery_max_concurrency,
            )
            for outcome in outcomes:
                if not outcome.ok:
                    logger.warning(
                        "Unexpected Foundry A2A enrichment failure for %s: %s",
                        outcome.item,
                        outcome.error,
                        exc_info=outcome.exc_info,
                    )

        return agents, skipped

    async def _collect_agent_names(
        self,
        project: AIProjectClient,
        provider_config: AzureAiFoundryProviderConfig,
    ) -> list[str]:
        configured_names = [name for name in (provider_config.agentNames or []) if name]
        if configured_names:
            return list(dict.fromkeys(configured_names))

        try:
            names: list[str] = []
            async for agent in project.agents.list():
                name = getattr(agent, "name", None)
                if name:
                    names.append(name)
            return names
        except Exception as exc:
            logger.error("Failed to list Azure AI Foundry agents: %s", exc, exc_info=True)
            raise RuntimeError(f"Failed to list Azure AI Foundry agents: {exc}") from exc

    async def _fetch_agent_details(
        self,
        project: AIProjectClient,
        names: list[str],
    ) -> tuple[list[Any], list[dict[str, Any]]]:
        if not names:
            return [], []

        outcomes = await run_bounded(
            names,
            project.agents.get,
            limit=settings.azure_foundry_discovery_max_concurrency,
        )
        for outcome in outcomes:
            if not outcome.ok:
                logger.warning(
                    "agents.get(%s) failed: %s",
                    outcome.item,
                    outcome.error,
                    exc_info=outcome.exc_info,
                )
        details = [outcome.result for outcome in outcomes if outcome.ok and outcome.result is not None]
        skipped = [
            {"runtimeArn": outcome.item, "reason": "agent_fetch_failed"} for outcome in outcomes if not outcome.ok
        ]
        return details, skipped

    @staticmethod
    def _is_a2a_enabled(detail: Any) -> bool:
        endpoint = getattr(detail, "agent_endpoint", None)
        protocols = AzureFoundryDiscoveryClient._endpoint_protocols(endpoint)
        return any(str(getattr(p, "value", p)).lower() == A2A_PROTOCOL_VALUE for p in protocols)

    @staticmethod
    def _endpoint_protocols(endpoint: Any) -> list[Any]:
        protocols = getattr(endpoint, "protocols", None)
        if protocols is None and isinstance(endpoint, Mapping):
            protocols = endpoint.get("protocols")
        if isinstance(protocols, str):
            protocols = [protocols]
        return list(protocols or [])

    @staticmethod
    def _matches_metadata_filter(detail: Any, required: dict[str, str]) -> bool:
        latest = AzureFoundryDiscoveryClient._latest_version(detail) or {}
        metadata = latest.get("metadata") if isinstance(latest, dict) else None
        metadata = metadata or {}
        return all(str(metadata.get(key)) == str(expected) for key, expected in required.items())

    @staticmethod
    def _latest_version(detail: Any) -> dict[str, Any] | None:
        versions = getattr(detail, "versions", None)
        latest = getattr(versions, "latest", None)
        if latest is None:
            return None
        if hasattr(latest, "as_dict"):
            try:
                return latest.as_dict()
            except Exception as e:
                logger.error("Failed to get latest version: %s", e)
        if hasattr(latest, "model_dump"):
            return latest.model_dump(mode="json")
        if isinstance(latest, dict):
            return latest
        return None

    def _transform_to_a2a_agent(
        self,
        *,
        detail: Any,
        project_endpoint: str,
        author_id: PydanticObjectId,
    ) -> A2AAgent:
        name = getattr(detail, "name", None)
        if not name:
            raise ValueError("Azure AI Foundry agent detail missing 'name'")

        latest = self._latest_version(detail) or {}
        version = str(latest.get("version") or "")
        status = str(latest.get("status") or "active").lower()
        is_ready = status == "active"
        agent_guid = latest.get("agent_guid")
        version_id = latest.get("id")
        created_at = latest.get("created_at")
        modified_at = (latest.get("metadata") or {}).get("modified_at") if isinstance(latest, dict) else None

        a2a_base_url = self._build_a2a_base_url(project_endpoint, name)

        endpoint = getattr(detail, "agent_endpoint", None)
        authorization_schemes = self._serialize_authorization_schemes(endpoint)
        embedded_card = self._embedded_card_payload(detail)

        skills = [{"tags": [], **s} for s in (embedded_card.get("skills") or []) if isinstance(s, dict)]
        description = embedded_card.get("description") or latest.get("description") or ""

        card_data: dict[str, Any] = {
            "name": name,
            "description": description or f"Azure Foundry agent {name}",
            "url": a2a_base_url,
            "version": embedded_card.get("version") or version or "0",
            "protocolVersion": "0.3",
            "capabilities": {"streaming": False},
            "defaultInputModes": ["text"],
            "defaultOutputModes": ["text"],
            "skills": skills,
        }

        return A2AAgent.from_a2a_agent_card(
            card_data=card_data,
            path=f"/{self._slug(name)}",
            author=author_id,
            config=AgentConfig(
                title=name,
                description=description or f"Azure Foundry agent {name}",
                url=a2a_base_url,
                enabled=is_ready,
                # A Foundry A2A endpoint serves both JSONRPC and HTTP+JSON at the
                # same URL; we use JSONRPC (its advertised preferredTransport).
                type=TRANSPORT_JSONRPC,
            ),
            tags=list(PROVIDER_TAGS),
            registeredBy="azure-foundry-federation",
            registeredAt=datetime.now(UTC),
            federationMetadata=AzureFoundryFederationMetadata(
                providerType=FederationProviderType.AZURE_AI_FOUNDRY,
                runtimeArn=name,
                agentName=name,
                agentVersion=version,
                agentGuid=agent_guid,
                versionId=version_id,
                status=status,
                createdAt=created_at,
                modifiedAt=modified_at,
                projectEndpoint=project_endpoint,
                a2aBaseUrl=a2a_base_url,
                agentCardPath=AGENT_CARD_PATH,
                authorizationSchemes=authorization_schemes,
            ),
            wellKnown={
                "enabled": True,
                "url": f"{a2a_base_url}/{AGENT_CARD_PATH}",
                "lastSyncStatus": "pending",
                "lastSyncVersion": version,
                "syncError": None,
                "lastSyncAt": None,
            },
        )

    async def _enrich_agent_card(
        self,
        agent: A2AAgent,
        http_client: a2a_http.AsyncClient,
    ) -> None:
        metadata = agent.federationMetadata
        if not isinstance(metadata, AzureFoundryFederationMetadata):
            self._mark_enrichment_failure(agent, "invalid Azure Foundry federation metadata")
            return

        a2a_base_url = metadata.a2aBaseUrl
        if not a2a_base_url:
            self._mark_enrichment_failure(agent, "missing a2aBaseUrl")
            return

        try:
            resolver = A2ACardResolver(
                httpx_client=http_client,
                base_url=a2a_base_url,
                agent_card_path=AGENT_CARD_PATH,
            )
            card = await resolver.get_agent_card()
        except Exception as exc:
            logger.warning("Foundry A2A enrichment failed for %s: %s", agent.card.name, exc)
            self._mark_enrichment_failure(agent, str(exc))
            return

        card_payload = card.model_dump(mode="json", by_alias=True, exclude_none=True)
        fallback = agent.card.model_dump(mode="json")
        # Preserve our authoritative URL (Foundry returns the same value but we
        # don't want a remote rewrite to drift it on enrichment failure paths).
        merged = {**fallback, **card_payload, "url": a2a_base_url}

        refreshed = A2AAgent.from_a2a_agent_card(
            card_data=merged,
            path=agent.path,
            author=agent.author,
            config=agent.config
            or AgentConfig(
                title=fallback.get("name", agent.card.name),
                description=fallback.get("description", "") or "",
                type=TRANSPORT_JSONRPC,
            ),
            tags=agent.tags,
            registeredBy=agent.registeredBy,
            registeredAt=agent.registeredAt,
            federationRefId=agent.federationRefId,
            federationMetadata=agent.federationMetadata,
            wellKnown=agent.wellKnown.model_dump(mode="json") if agent.wellKnown else None,
        )

        agent.card = pin_interface_urls(refreshed.card)
        if agent.config is not None:
            # No transport derivation needed: a Foundry A2A endpoint serves both
            # JSONRPC and HTTP+JSON at the same URL, so config.type stays as set in
            # _transform_to_a2a_agent (JSONRPC). Only the URL is refreshed here.
            agent.config.url = a2a_base_url

        if agent.wellKnown is not None:
            agent.wellKnown.lastSyncStatus = "success"
            agent.wellKnown.syncError = None
            agent.wellKnown.lastSyncAt = datetime.now(UTC)
            agent.wellKnown.lastSyncVersion = str(agent.card.version)

        metadata.enrichmentError = None

    @staticmethod
    def _mark_enrichment_failure(agent: A2AAgent, message: str) -> None:
        if agent.wellKnown is not None:
            agent.wellKnown.lastSyncStatus = "failed"
            agent.wellKnown.syncError = message
            agent.wellKnown.lastSyncAt = datetime.now(UTC)
        metadata = agent.federationMetadata
        if metadata is not None:
            metadata.enrichmentError = f"a2a enrichment failed: {message}"

    @staticmethod
    def _embedded_card_payload(detail: Any) -> dict[str, Any]:
        card = getattr(detail, "agent_card", None)
        if card is None:
            return {}
        if hasattr(card, "as_dict"):
            try:
                return card.as_dict() or {}
            except Exception as e:
                logger.error(f"Failed to embed card payload: {e}")
        if hasattr(card, "model_dump"):
            return card.model_dump(mode="json")
        if isinstance(card, dict):
            return card
        return {}

    @staticmethod
    def _serialize_authorization_schemes(endpoint: Any) -> list[dict[str, Any]]:
        schemes = getattr(endpoint, "authorization_schemes", None) or []
        result: list[dict[str, Any]] = []
        for scheme in schemes:
            if hasattr(scheme, "as_dict"):
                try:
                    result.append(scheme.as_dict())
                    continue
                except Exception as e:
                    logger.warning(f"{type(e)}: {e}")
            if hasattr(scheme, "model_dump"):
                result.append(scheme.model_dump(mode="json"))
                continue
            if isinstance(scheme, dict):
                result.append(scheme)
        return result

    @staticmethod
    def _build_a2a_base_url(project_endpoint: str, agent_name: str) -> str:
        return f"{project_endpoint.rstrip('/')}/agents/{agent_name}/endpoint/protocols/a2a"

    @staticmethod
    def _slug(value: str) -> str:
        cleaned = value.strip().lower().replace(" ", "-").replace("_", "-")
        return "".join(ch for ch in cleaned if ch.isalnum() or ch in "-/")

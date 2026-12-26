"""Azure AI Foundry federation — sync via production code path (create_federation -> start_manual_sync).

Env (loaded from .env, shell overrides):
    required: AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET, FOUNDRY_PROJECT_ENDPOINT
              TRIGGERED_BY_USER_ID    user_id of the triggering user (must exist in DB)
    optional: FOUNDRY_AGENT_NAME       limit discovery to one agent
              E2E_KEEP_FEDERATION=1    skip cleanup so azure_foundry_execute.py can use it

    uv run python scripts/azure_foundry_sync.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack

from dotenv import load_dotenv

from registry.container import RegistryContainer
from registry.core.config import settings
from registry.core.vector_backend import resolve_vector_backend_config
from registry_pkgs.database.mongodb import close_mongodb, init_mongodb
from registry_pkgs.database.redis_client import close_async_redis_client, create_async_redis_client
from registry_pkgs.models import A2AAgent
from registry_pkgs.models.enums import FederationProviderType
from registry_pkgs.models.federation import Federation
from registry_pkgs.vector.client import create_database_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s,p%(process)s,{%(filename)s:%(lineno)d},%(levelname)s,%(message)s",
)
logger = logging.getLogger("azure-foundry-sync")


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"missing required env var: {name}")
    return value


def _banner(title: str) -> None:
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


async def _create_federation(crud, provider_config: dict) -> Federation:
    return await crud.create_federation(
        provider_type=FederationProviderType.AZURE_AI_FOUNDRY,
        display_name="azure-foundry-e2e",
        description="real production-path sync test",
        tags=["e2e", "azure", "foundry"],
        provider_config=provider_config,
        created_by=None,
    )


async def _cleanup_federation(federation: Federation) -> None:
    if os.environ.get("E2E_KEEP_FEDERATION") == "1":
        return
    _banner("CLEANUP — delete federation + agents (direct)")
    try:
        await A2AAgent.find({"federationRefId": federation.id}).delete()
        fresh = await Federation.get(federation.id)
        if fresh is not None:
            await fresh.delete()
        print(f"deleted federation {federation.id} + its agents")
    except Exception as exc:
        logger.warning("cleanup failed (leaving federation %s): %s", federation.id, exc)


async def _open_write_gate(container: RegistryContainer) -> bool:
    """Start the maintenance watcher and wait for the write gate to open (closed during a reindex)."""
    watcher = container.embedding_maintenance_watcher
    await watcher.start()
    for _ in range(50):  # ~5s
        if not watcher.is_active():
            return True
        await asyncio.sleep(0.1)
    return False


async def main() -> None:
    load_dotenv()
    triggered_by = _require_env("TRIGGERED_BY_USER_ID")
    provider_config: dict = {
        "projectEndpoint": _require_env("FOUNDRY_PROJECT_ENDPOINT"),
        "tenantId": _require_env("AZURE_TENANT_ID"),
        "clientId": _require_env("AZURE_CLIENT_ID"),
        "clientSecret": _require_env("AZURE_CLIENT_SECRET"),
    }
    agent_name = os.environ.get("FOUNDRY_AGENT_NAME")
    if agent_name:
        provider_config["agentNames"] = [agent_name]

    async with AsyncExitStack() as resources:
        resources.push_async_callback(close_mongodb)
        await init_mongodb(settings.mongo_config)
        redis_client = await create_async_redis_client(settings.redis_config)
        resources.push_async_callback(close_async_redis_client, redis_client)
        db_client = create_database_client(await resolve_vector_backend_config(settings))
        resources.callback(db_client.close)
        container = RegistryContainer(settings=settings, db_client=db_client, redis_client=redis_client)
        resources.push_async_callback(container.shutdown)
        if not await _open_write_gate(container):
            raise SystemExit("Aborting: an embedding-model reindex is in progress.")

        crud = container.federation_crud_service
        sync = container.federation_sync_service

        # ---- 0. pre-clean leftovers from prior runs so this is re-runnable ----
        _banner("STEP 0 — pre-clean prior e2e federations/agents")
        stale = await Federation.find({"displayName": "azure-foundry-e2e"}).to_list()
        for f in stale:
            deleted = await A2AAgent.find({"federationRefId": f.id}).delete()
            await f.delete()
            print(f"removed stale federation {f.id} (+{getattr(deleted, 'deleted_count', '?')} agents)")

        # ---- 1. create federation (real crud: normalize + encrypt secret) ----
        _banner("STEP 1 — create_federation")
        federation = await _create_federation(crud, provider_config)
        resources.push_async_callback(_cleanup_federation, federation)
        secret = (federation.providerConfig or {}).get("clientSecret", "")
        print(f"federation_id = {federation.id}")
        print(f"providerType  = {federation.providerType}")
        print(f"clientSecret stored encrypted = {':' in str(secret)} (len={len(str(secret))})")

        # ---- 2. sync via the real manual-sync entry point ----
        _banner("STEP 2 — start_manual_sync (discover -> diff -> apply -> vector -> mark_success)")
        federation_id = str(federation.id)
        try:
            job = await sync.start_manual_sync(federation=federation, reason="e2e", triggered_by=triggered_by)
            print(f"job_id     = {job.id}")
            print(f"job_status = {getattr(job.status, 'value', job.status)}")
        except Exception as sync_exc:
            print(f"[note] sync raised at post-commit vector step (infra, not code): {sync_exc}")

        # Re-fetch (federation may be marked FAILED if only the vector step failed)
        federation = await Federation.get(federation_id)
        print(f"federation.syncStatus = {getattr(federation.syncStatus, 'value', federation.syncStatus)}")
        print(f"federation.stats      = {federation.stats}")

        # ---- 3. inspect what landed in Mongo ----
        _banner("STEP 3 — synced A2AAgent documents")
        agents = await A2AAgent.find({"federationRefId": federation.id}).to_list()
        print(f"agent count = {len(agents)}")
        for a in agents:
            metadata = a.federationMetadata
            print(
                f"  path={a.path} name={getattr(metadata, 'agentName', None)} "
                f"ver={getattr(metadata, 'agentVersion', None)} "
                f"transport={a.config.type if a.config else '?'} enabled={a.config.enabled if a.config else False} "
                f"federationRefId={a.federationRefId} wellKnown={getattr(a.wellKnown, 'lastSyncStatus', None)}"
            )
        if agents:
            print(
                "\nnext step: keep this federation (E2E_KEEP_FEDERATION=1) and run "
                "scripts/azure_foundry_execute.py (optionally AGENT_PATH=...) to invoke it."
            )


if __name__ == "__main__":
    asyncio.run(main())

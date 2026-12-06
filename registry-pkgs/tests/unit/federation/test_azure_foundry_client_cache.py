from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError
from beanie import PydanticObjectId

from registry_pkgs.core import a2a_http
from registry_pkgs.federation.azure_foundry_auth import AzureFoundryAuthService
from registry_pkgs.federation.azure_foundry_client_cache import AzureEntraAuth, AzureFoundryClientCache
from registry_pkgs.federation.provider_endpoints import FoundryHostNotAllowedError
from registry_pkgs.models.enums import FederationProviderType

_KEY = b"0" * 32
_FED_GET = "registry_pkgs.federation.azure_foundry_client_cache.Federation.get"
_CSC = "registry_pkgs.federation.azure_foundry_client_cache.ClientSecretCredential"
_DAC = "registry_pkgs.federation.azure_foundry_client_cache.DefaultAzureCredential"

_CS_CFG = {
    "projectEndpoint": "https://acc.services.ai.azure.com/api/projects/p",
    "tenantId": "tenant",
    "clientId": "client",
    "clientSecret": "plain-secret",
    "sendPreviewHeader": False,
}
_MI_CFG = {"projectEndpoint": "https://acc.services.ai.azure.com/api/projects/p", "sendPreviewHeader": False}


def _cache() -> AzureFoundryClientCache:
    return AzureFoundryClientCache(encryption_key=_KEY)


def _agent(*, federation_id: PydanticObjectId | None) -> SimpleNamespace:
    return SimpleNamespace(federationRefId=federation_id, path="test-agent")


def _federation(cfg: dict, *, updated_at: datetime | None = None, provider_type: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=PydanticObjectId(),
        providerType=provider_type or FederationProviderType.AZURE_AI_FOUNDRY.value,
        updatedAt=updated_at or datetime.now(UTC),
        providerConfig=cfg,
    )


def _csc(token: str = "tok", *, expires_in: int = 3600, fail: bool = False) -> MagicMock:
    """A ClientSecretCredential mock supporting async-context-manager + get_token."""
    cred = MagicMock()
    if fail:
        cred.get_token = AsyncMock(side_effect=ClientAuthenticationError("bad secret"))
    else:
        cred.get_token = AsyncMock(return_value=AccessToken(token, int(time.time()) + expires_in))
    cred.__aenter__ = AsyncMock(return_value=cred)
    cred.__aexit__ = AsyncMock(return_value=None)
    return cred


def _dac(token: str = "mtok", *, expires_in: int = 3600) -> MagicMock:
    cred = MagicMock()
    cred.get_token = AsyncMock(return_value=AccessToken(token, int(time.time()) + expires_in))
    cred.close = AsyncMock()
    return cred


@pytest.mark.asyncio
async def test_get_auth_service_returns_stable_facade():
    federation_id = PydanticObjectId()
    federation = _federation(_CS_CFG)
    federation.id = federation_id
    fed_get = AsyncMock(return_value=federation)
    cache = _cache()

    with patch(_FED_GET, new=fed_get):
        first = await cache.get_auth_service(federation_id)
        second = await cache.get_auth_service(federation_id)

    assert first is second
    assert isinstance(first, AzureFoundryAuthService)
    assert fed_get.await_count == 1  # state (and Federation.get) built once
    await cache.close()


@pytest.mark.asyncio
async def test_concurrent_get_auth_service_builds_state_once():
    federation_id = PydanticObjectId()
    federation = _federation(_CS_CFG)
    federation.id = federation_id
    calls = 0

    async def slow_get(_fid):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return federation

    cache = _cache()
    with patch(_FED_GET, side_effect=slow_get):
        a, b = await asyncio.gather(cache.get_auth_service(federation_id), cache.get_auth_service(federation_id))

    assert a is b
    assert calls == 1
    await cache.close()


@pytest.mark.asyncio
async def test_missing_federation_raises():
    cache = _cache()
    with patch(_FED_GET, new=AsyncMock(return_value=None)):
        with pytest.raises(ValueError, match="not found"):
            await cache.get_auth_service(PydanticObjectId())


@pytest.mark.asyncio
async def test_wrong_provider_type_raises():
    federation = _federation({}, provider_type=FederationProviderType.AWS_AGENTCORE.value)
    cache = _cache()
    with patch(_FED_GET, new=AsyncMock(return_value=federation)):
        with pytest.raises(ValueError, match="is not azure_ai_foundry"):
            await cache.get_auth_service(federation.id)


@pytest.mark.asyncio
async def test_client_secret_token_cached_no_persistent_credential():
    """AC: two sequential fetches build exactly one disposable ClientSecretCredential; token reused."""
    federation_id = PydanticObjectId()
    csc_factory = MagicMock(return_value=_csc("tok1"))
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_CS_CFG))), patch(_CSC, new=csc_factory):
        t1 = await cache.get_access_token(federation_id)
        t2 = await cache.get_access_token(federation_id)

    assert t1.token == "tok1"
    assert t2 is t1  # cached AccessToken value reused
    assert csc_factory.call_count == 1
    # No persistent credential object retained on the state.
    assert cache._states[federation_id].long_lived_credential is None
    await cache.close()


@pytest.mark.asyncio
async def test_client_secret_token_refetched_when_near_expiry():
    federation_id = PydanticObjectId()
    csc_factory = MagicMock(side_effect=[_csc("old", expires_in=10), _csc("new", expires_in=3600)])
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_CS_CFG))), patch(_CSC, new=csc_factory):
        t1 = await cache.get_access_token(federation_id)  # near-expiry -> not cached effectively
        t2 = await cache.get_access_token(federation_id)  # forces a fresh fetch

    assert t1.token == "old"
    assert t2.token == "new"
    assert csc_factory.call_count == 2
    await cache.close()


@pytest.mark.asyncio
async def test_concurrent_client_secret_fetch_dedups():
    """AC: two concurrent fetches with no cached token -> one credential construction + one fetch."""
    federation_id = PydanticObjectId()
    fetches = 0

    def make_cred(*a, **k):
        cred = MagicMock()

        async def slow_get_token(_scope):
            nonlocal fetches
            fetches += 1
            await asyncio.sleep(0)
            return AccessToken("tok", int(time.time()) + 3600)

        cred.get_token = slow_get_token
        cred.__aenter__ = AsyncMock(return_value=cred)
        cred.__aexit__ = AsyncMock(return_value=None)
        return cred

    csc_factory = MagicMock(side_effect=make_cred)
    cache = _cache()
    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_CS_CFG))), patch(_CSC, new=csc_factory):
        a, b = await asyncio.gather(cache.get_access_token(federation_id), cache.get_access_token(federation_id))

    assert a is b
    assert fetches == 1
    assert csc_factory.call_count == 1
    await cache.close()


@pytest.mark.asyncio
async def test_build_headers_includes_preview_when_opted_in():
    federation_id = PydanticObjectId()
    cfg = {**_CS_CFG, "sendPreviewHeader": True}
    cache = _cache()
    with (
        patch(_FED_GET, new=AsyncMock(return_value=_federation(cfg))),
        patch(_CSC, new=MagicMock(return_value=_csc("t"))),
    ):
        headers = await cache.build_headers(federation_id)
    assert headers["Authorization"] == "Bearer t"
    assert headers["Foundry-Features"] == "HostedAgents=V1Preview"
    await cache.close()


@pytest.mark.asyncio
async def test_managed_identity_credential_built_once_sequential():
    """AC: DefaultAzureCredential is constructed once and reused across N calls."""
    federation_id = PydanticObjectId()
    dac_factory = MagicMock(return_value=_dac("mtok"))
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_MI_CFG))), patch(_DAC, new=dac_factory):
        t1 = await cache.get_access_token(federation_id)
        t2 = await cache.get_access_token(federation_id)
        t3 = await cache.get_access_token(federation_id)

    assert t1.token == t2.token == t3.token == "mtok"
    assert dac_factory.call_count == 1
    await cache.close()


@pytest.mark.asyncio
async def test_managed_identity_credential_built_once_concurrent():
    federation_id = PydanticObjectId()
    dac_factory = MagicMock(side_effect=lambda *a, **k: _dac("mtok"))
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_MI_CFG))), patch(_DAC, new=dac_factory):
        await cache.get_auth_service(federation_id)  # build state first (serialized)
        await asyncio.gather(cache.get_access_token(federation_id), cache.get_access_token(federation_id))

    assert dac_factory.call_count == 1
    await cache.close()


@pytest.mark.asyncio
async def test_throttled_auth_failure_rebuild_propagates_original_error():
    """A second auth failure inside the throttle window reuses the state and surfaces the error."""
    federation_id = PydanticObjectId()
    fed_get = AsyncMock(return_value=_federation(_CS_CFG))
    csc_factory = MagicMock(side_effect=lambda *a, **k: _csc(fail=True))
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_CSC, new=csc_factory):
        with pytest.raises(ClientAuthenticationError):
            await cache.get_access_token(federation_id)
        with pytest.raises(ClientAuthenticationError):
            await cache.get_access_token(federation_id)

    assert fed_get.await_count == 2  # initial build + the first call's rebuild; the second is throttled
    assert csc_factory.call_count == 3  # failure + post-rebuild retry, then one failure with no rebuild
    await cache.close()


@pytest.mark.asyncio
async def test_auth_failure_rebuild_heals_rotated_secret():
    """A worker with no invalidate() picks up a rotated clientSecret via the reactive rebuild."""
    federation_id = PydanticObjectId()
    fed_get = AsyncMock(side_effect=[_federation(_CS_CFG), _federation({**_CS_CFG, "clientSecret": "rotated"})])
    csc_factory = MagicMock(side_effect=[_csc(fail=True), _csc("healed")])
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_CSC, new=csc_factory):
        token = await cache.get_access_token(federation_id)

    assert token.token == "healed"
    assert csc_factory.call_count == 2  # bounded: exactly one rebuild
    assert fed_get.await_count == 2  # initial build + one rebuild
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_bounded_to_one_when_secret_still_bad():
    """A rebuilt credential that still fails is not retried past one rebuild; the error surfaces."""
    federation_id = PydanticObjectId()
    fed_get = AsyncMock(side_effect=[_federation(_CS_CFG), _federation({**_CS_CFG, "clientSecret": "still-bad"})])
    csc_factory = MagicMock(side_effect=[_csc(fail=True), _csc(fail=True)])
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_CSC, new=csc_factory):
        with pytest.raises(ClientAuthenticationError):
            await cache.get_access_token(federation_id)

    assert csc_factory.call_count == 2  # one rebuild only, then surfaces
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_mode_switch_dispatches_managed_identity():
    """AC: a rebuild that clears clientSecret flips to managed_identity and succeeds via DefaultAzureCredential."""
    federation_id = PydanticObjectId()
    old = datetime.now(UTC)
    new = old + timedelta(seconds=5)
    fed_get = AsyncMock(side_effect=[_federation(_CS_CFG, updated_at=old), _federation(_MI_CFG, updated_at=new)])
    csc_factory = MagicMock(side_effect=[_csc(fail=True)])
    dac_factory = MagicMock(return_value=_dac("managed-tok"))
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_CSC, new=csc_factory), patch(_DAC, new=dac_factory):
        token = await cache.get_access_token(federation_id)

    assert token.token == "managed-tok"
    assert csc_factory.call_count == 1  # only the failing client_secret fetch
    assert dac_factory.call_count == 1  # switched to managed identity
    assert cache._states[federation_id].mode == "managed_identity"
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_client_secret_drops_cached_token():
    federation_id = PydanticObjectId()
    csc_factory = MagicMock(side_effect=[_csc("first"), _csc("second")])
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_CS_CFG))), patch(_CSC, new=csc_factory):
        t1 = await cache.get_access_token(federation_id)
        await cache.force_rebuild(federation_id)
        t2 = await cache.get_access_token(federation_id)

    assert t1.token == "first"
    assert t2.token == "second"  # re-fetched after invalidate
    assert csc_factory.call_count == 2
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_managed_identity_preserves_credential_identity():
    """invalidate() must not tear down a still-valid, shared DefaultAzureCredential when the
    federation stays in managed_identity mode: closing it here could race a concurrent caller's
    in-flight get_token() call against the same credential — the exact hazard this cache's
    mode-conditional design exists to avoid."""
    federation_id = PydanticObjectId()
    credential = _dac("m1")
    dac_factory = MagicMock(return_value=credential)
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_MI_CFG))), patch(_DAC, new=dac_factory):
        await cache.get_access_token(federation_id)
        await cache.force_rebuild(federation_id)
        await cache.get_access_token(federation_id)

    credential.close.assert_not_awaited()  # same object identity before and after invalidate()
    assert dac_factory.call_count == 1
    assert cache._states[federation_id].long_lived_credential is credential
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_does_not_close_credential_during_in_flight_get_token():
    """Regression for the reintroduced close-while-in-use hazard: invalidate() running while
    another caller is mid-get_token() on the same shared managed_identity credential must not
    close it out from under that caller."""
    federation_id = PydanticObjectId()
    token_requested = asyncio.Event()
    release_token = asyncio.Event()
    call_count = 0

    async def get_token_side_effect(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return AccessToken("first", int(time.time()) + 3600)
        token_requested.set()
        await release_token.wait()
        return AccessToken("mtok", int(time.time()) + 3600)

    credential = MagicMock()
    credential.close = AsyncMock()
    credential.get_token = AsyncMock(side_effect=get_token_side_effect)
    dac_factory = MagicMock(return_value=credential)
    cache = _cache()

    with patch(_FED_GET, new=AsyncMock(return_value=_federation(_MI_CFG))), patch(_DAC, new=dac_factory):
        await cache.get_access_token(federation_id)  # build state + credential up front

        fetch_task = asyncio.create_task(cache.get_access_token(federation_id))
        await token_requested.wait()  # fetch_task is now mid-get_token()

        rebuild_task = asyncio.create_task(cache.force_rebuild(federation_id))
        await asyncio.sleep(0)
        assert not rebuild_task.done()
        credential.close.assert_not_awaited()  # must not tear down the in-flight credential

        release_token.set()
        token = await fetch_task
        await rebuild_task

    assert token.token == "mtok"
    credential.close.assert_not_awaited()
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_mode_switch_client_secret_to_managed():
    federation_id = PydanticObjectId()
    fed_get = AsyncMock(side_effect=[_federation(_CS_CFG), _federation(_MI_CFG)])
    csc_factory = MagicMock(return_value=_csc("cs"))
    dac_factory = MagicMock(return_value=_dac("mi"))
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_CSC, new=csc_factory), patch(_DAC, new=dac_factory):
        t1 = await cache.get_access_token(federation_id)  # client_secret
        await cache.force_rebuild(federation_id)
        t2 = await cache.get_access_token(federation_id)  # managed after config now clears secret

    assert t1.token == "cs"
    assert t2.token == "mi"
    assert cache._states[federation_id].mode == "managed_identity"
    await cache.close()


@pytest.mark.asyncio
async def test_rebuild_mode_switch_managed_to_client_secret_closes_credential():
    federation_id = PydanticObjectId()
    fed_get = AsyncMock(side_effect=[_federation(_MI_CFG), _federation(_CS_CFG)])
    dac = _dac("mi")
    dac_factory = MagicMock(return_value=dac)
    csc_factory = MagicMock(return_value=_csc("cs"))
    cache = _cache()

    with patch(_FED_GET, new=fed_get), patch(_DAC, new=dac_factory), patch(_CSC, new=csc_factory):
        t1 = await cache.get_access_token(federation_id)  # managed_identity
        await cache.force_rebuild(federation_id)
        t2 = await cache.get_access_token(federation_id)  # client_secret after config now sets a secret

    assert t1.token == "mi"
    assert t2.token == "cs"
    dac.close.assert_awaited_once()  # old managed credential closed on mode switch away (no leak)
    assert cache._states[federation_id].mode == "client_secret"
    await cache.close()


@pytest.mark.asyncio
async def test_get_client_reuses_client_and_facade():
    federation_id = PydanticObjectId()
    federation = _federation(_CS_CFG)
    federation.id = federation_id
    fed_get = AsyncMock(return_value=federation)
    cache = _cache()

    with patch(_FED_GET, new=fed_get):
        client = await cache.get_client(_agent(federation_id=federation_id))
        same = await cache.get_client(_agent(federation_id=federation_id))

    assert same is client
    assert isinstance(client.auth, AzureEntraAuth)
    assert client.auth._auth_service is cache._facades[federation_id]
    assert fed_get.await_count == 1
    await cache.close()


@pytest.mark.asyncio
async def test_azure_agent_without_federation_ref_raises():
    cache = _cache()
    with pytest.raises(ValueError, match="federationRefId"):
        await cache.get_client(_agent(federation_id=None))


@pytest.mark.asyncio
async def test_rebuild_cannot_interleave_get_client_build():
    """Regression: get_client builds state + client under one lock; invalidate cannot slip between."""
    federation_id = PydanticObjectId()
    federation = _federation(_CS_CFG)
    federation.id = federation_id
    build_started = asyncio.Event()
    release = asyncio.Event()

    async def slow_get(_fid):
        build_started.set()
        await release.wait()
        return federation

    cache = _cache()
    with patch(_FED_GET, side_effect=slow_get):
        get_task = asyncio.create_task(cache.get_client(_agent(federation_id=federation_id)))
        await build_started.wait()
        inv_task = asyncio.create_task(cache.force_rebuild(federation_id))
        await asyncio.sleep(0)
        assert not inv_task.done(), "invalidate must block on the build lock"
        release.set()
        client = await get_task
        await inv_task

    assert not client.is_closed
    assert cache._clients[federation_id] is client
    # client_secret mode always gets a fresh state on invalidate() (not removed outright) —
    # the next access re-fetches a token rather than reusing a stale one.
    assert federation_id in cache._states
    assert cache._states[federation_id].cached_token is None
    await cache.close()


@pytest.mark.asyncio
async def test_close_closes_clients_and_managed_credentials():
    federation_id = PydanticObjectId()
    managed = _dac("m")
    cache = _cache()

    with (
        patch(_FED_GET, new=AsyncMock(return_value=_federation(_MI_CFG))),
        patch(_DAC, new=MagicMock(return_value=managed)),
    ):
        await cache.get_access_token(federation_id)  # builds managed credential
        client = await cache.get_client(_agent(federation_id=federation_id))
        await cache.close()

    assert client.is_closed
    managed.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_azure_entra_auth_injects_headers():
    auth_service = MagicMock()
    auth_service.build_headers = AsyncMock(return_value={"Authorization": "Bearer entra-token"})
    auth = AzureEntraAuth(auth_service)
    request = a2a_http.Request(
        "POST", "https://acc.services.ai.azure.com/api/projects/p/agents/a/endpoint/protocols/a2a"
    )

    authed = await anext(auth.async_auth_flow(request))

    assert authed.headers["Authorization"] == "Bearer entra-token"
    auth_service.build_headers.assert_awaited_once()


@pytest.mark.asyncio
async def test_azure_entra_auth_requires_foundry_host():
    build_headers = AsyncMock()
    send = AsyncMock()
    auth = AzureEntraAuth(MagicMock(build_headers=build_headers))
    async with a2a_http.AsyncClient(auth=auth, transport=a2a_http.MockTransport(send)) as client:
        with pytest.raises(FoundryHostNotAllowedError, match="other.example.com"):
            await client.get("https://other.example.com")
    build_headers.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_age_boundary_rebuilds_preview_without_updated_at_change():
    federation_id = PydanticObjectId()
    fed = _federation(_CS_CFG)
    cache = _cache()
    with patch(_FED_GET, new=AsyncMock(return_value=fed)) as get, patch(_CSC, return_value=_csc("token")):
        await cache.build_headers(federation_id)
        fed.providerConfig = {**_CS_CFG, "sendPreviewHeader": True}
        cache._states[federation_id].built_at = time.monotonic() - 600
        headers = await cache.build_headers(federation_id)
        assert headers["Foundry-Features"] == "HostedAgents=V1Preview"
        assert get.await_count == 2
    await cache.close()


@pytest.mark.asyncio
async def test_auth_rebuild_throttle_does_not_block_known_config_change():
    federation_id = PydanticObjectId()
    fed = _federation(_CS_CFG)
    cache = _cache()
    with patch(_FED_GET, new=AsyncMock(return_value=fed)) as get:
        await cache.force_rebuild(federation_id, auth_failure=True)
        await cache.force_rebuild(federation_id, auth_failure=True)
        assert get.await_count == 1
        fed.providerConfig = {**_CS_CFG, "clientId": "new-client"}
        cfg = await cache.force_rebuild(federation_id)
        assert cfg.clientId == "new-client"
        assert get.await_count == 2
    await cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,status,expected,rebuilds",
    [("GET", 401, 2, 1), ("POST", 401, 1, 1), ("GET", 403, 1, 1), ("POST", 403, 1, 1), ("POST", 500, 1, 0)],
)
async def test_auth_replay_is_bounded_and_safe(method, status, expected, rebuilds):
    facade = MagicMock()
    facade.build_headers = AsyncMock(
        side_effect=[{"Authorization": "Bearer old", "Foundry-Features": "x"}, {"Authorization": "Bearer new"}]
    )
    facade.rebuild_after_auth_failure = AsyncMock()
    requests = []

    async def send(request):
        requests.append(dict(request.headers))
        return a2a_http.Response(status)

    async with a2a_http.AsyncClient(auth=AzureEntraAuth(facade), transport=a2a_http.MockTransport(send)) as client:
        response = await client.request(method, "https://acc.services.ai.azure.com")
    assert response.status_code == status
    assert len(requests) == expected
    assert facade.rebuild_after_auth_failure.await_count == rebuilds
    if expected == 2:
        assert requests[1]["authorization"] == "Bearer new"
        assert "foundry-features" not in requests[1]

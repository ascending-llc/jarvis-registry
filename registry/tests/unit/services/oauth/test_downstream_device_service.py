"""Unit tests for downstream Device Authorization Grant service helpers."""

import asyncio
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from fakeredis import FakeAsyncRedis

from registry.services.oauth import downstream_device_service
from registry.services.oauth.downstream_device_service import (
    DeviceCodeNotFoundError,
    create_device_authorization,
    mark_device_approved,
    mark_device_denied,
    mark_device_failed,
    resolve_device_nonce,
)
from registry.services.server_service import ServerServiceV1
from registry_pkgs.core.consent_store import PendingConsentStore
from registry_pkgs.core.downstream_oauth import DEVICE_CODE_GRANT_TYPE
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol, OAuthStateStore


def _stateful_store(initial_state: dict | None = None) -> Mock:
    store = Mock(spec=DownstreamOAuthStoreProtocol)
    state = dict(initial_state) if initial_state is not None else None

    def get_device_code(device_code: str) -> dict | None:
        return dict(state) if state is not None else None

    def update_device_code(device_code: str, data: dict) -> bool:
        nonlocal state
        state = dict(data)
        return True

    store.get_user_code.return_value = "device-1"
    store.get_device_code.side_effect = get_device_code
    store.update_device_code.side_effect = update_device_code
    store.current_state = lambda: state
    return store


async def test_resolve_device_nonce_normalizes_code_and_returns_stable_nonce() -> None:
    store = _stateful_store({"status": "pending", "nonce": "nonce-1"})

    nonce = await resolve_device_nonce(" abcd efgh ", store)

    assert nonce == "nonce-1"
    store.get_user_code.assert_awaited_once_with("ABCD-EFGH")


@pytest.mark.parametrize("state", [None, {"status": "approved", "nonce": "nonce-1"}, {"status": "pending"}])
async def test_resolve_device_nonce_rejects_invalid_state(state: dict | None) -> None:
    store = _stateful_store(state)

    with pytest.raises(DeviceCodeNotFoundError):
        await resolve_device_nonce("ABCD-EFGH", store)


async def test_device_status_helpers_preserve_binding_fields() -> None:
    store = _stateful_store(
        {
            "status": "pending",
            "user_id": "requested-user",
            "client_id": "client-1",
            "server_path": "github",
        }
    )

    assert await mark_device_denied("device-1", store) is True
    assert store.current_state()["status"] == "denied"

    assert await mark_device_failed("device-1", store) is True
    assert store.current_state()["status"] == "failed"

    assert await mark_device_approved("device-1", "verified-user", store) is True
    assert store.current_state() == {
        "status": "approved",
        "user_id": "verified-user",
        "client_id": "client-1",
        "server_path": "github",
    }


@pytest.mark.asyncio
async def test_create_device_authorization_cleans_up_when_pending_consent_save_fails() -> None:
    server_service = Mock()
    server_service.extract_server_path = AsyncMock(return_value="/github")
    server_service.get_server_by_path = AsyncMock(return_value=Mock())
    store = Mock(spec=DownstreamOAuthStoreProtocol)
    store.get_client.return_value = {
        "grant_types": ["urn:ietf:params:oauth:grant-type:device_code"],
    }
    pending_store = Mock(spec=PendingConsentStore)
    pending_store.save.side_effect = RuntimeError("redis unavailable")

    with pytest.raises(RuntimeError, match="redis unavailable"):
        await create_device_authorization(
            user_id="507f1f77bcf86cd799439011",
            server_path="github",
            client_id="client-1",
            scope=None,
            server_service=server_service,
            store=store,
            pending_store=pending_store,
        )

    device_code = store.save_device_authorization.await_args.kwargs["device_code"]
    user_code = store.save_device_authorization.await_args.kwargs["user_code"]
    store.consume_device_code.assert_awaited_once_with(device_code)
    store.delete_user_code.assert_awaited_once_with(user_code)


@pytest.mark.parametrize("cancel_scope", [True, False], ids=["request-scope", "asyncio-task"])
async def test_cancel_during_pending_consent_save_removes_device_and_user_codes(
    monkeypatch: pytest.MonkeyPatch,
    cancel_scope: bool,
) -> None:
    server_service = Mock(spec=ServerServiceV1)
    server_service.extract_server_path.return_value = "/github"
    user_code = "ABCD-EFGH"
    monkeypatch.setattr(downstream_device_service, "generate_user_code", lambda: user_code)
    saving_consent = asyncio.Event()

    async def wait_for_cancellation(nonce: str, data: dict, ttl_seconds: int) -> None:
        saving_consent.set()
        await anyio.sleep_forever()

    pending_store = Mock(spec=PendingConsentStore)
    pending_store.save.side_effect = wait_for_cancellation
    request_scope = anyio.CancelScope()

    async with FakeAsyncRedis(decode_responses=True) as redis:
        store = OAuthStateStore(redis, "test", "test-secret-hash-key")
        await store.save_client("client-1", {"grant_types": [DEVICE_CODE_GRANT_TYPE]})
        consume = store.consume_device_code

        async def consume_with_network_checkpoint(code: str) -> dict | None:
            # FakeAsyncRedis may complete commands without yielding to cancellation.
            await anyio.sleep(0)
            return await consume(code)

        monkeypatch.setattr(store, "consume_device_code", consume_with_network_checkpoint)

        async def authorize() -> None:
            with request_scope:
                await create_device_authorization(
                    user_id="507f1f77bcf86cd799439011",
                    server_path="github",
                    client_id="client-1",
                    scope=None,
                    server_service=server_service,
                    store=store,
                    pending_store=pending_store,
                )

        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(authorize())
            await asyncio.wait_for(saving_consent.wait(), timeout=5)
            device_code = await store.get_user_code(user_code)
            assert device_code is not None
            assert await store.get_device_code(device_code) is not None
            if cancel_scope:
                request_scope.cancel()
            else:
                task.cancel()

        assert request_scope.cancelled_caught if cancel_scope else task.cancelled()
        assert await store.get_device_code(device_code) is None
        assert await store.get_user_code(user_code) is None

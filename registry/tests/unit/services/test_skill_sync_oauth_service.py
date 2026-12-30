import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId
from fakeredis import FakeAsyncRedis
from httpx2 import Response
from redis.exceptions import RedisError

from registry.services.skill_sync_oauth_service import SkillSyncFlow, SkillSyncOAuthService
from registry.utils.crypto_utils import encrypt_value
from registry_pkgs.oauth.flow_state_manager import FlowStateManager


def _source():
    return SimpleNamespace(
        id=PydanticObjectId(),
        configRevision=2,
        githubAppClientId="client-id",
        githubAppClientSecretEncrypted=encrypt_value("client-secret"),
    )


@pytest.mark.asyncio
async def test_authorization_url_uses_pkce_and_persists_flow() -> None:
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.create_flow_metadata.return_value = SimpleNamespace(state="encoded-state", authorization_url="")
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=MagicMock(),
        client_factory=MagicMock(),
    )

    url = await service.create_authorization_url(
        source=_source(),
        user_id="000000000000000000000001",
        redirect_uri="https://registry.example/callback",
    )

    assert "code_challenge=" in url
    assert "code_challenge_method=S256" in url
    assert "state=encoded-state" in url
    flow_manager.create_flow.assert_called_once()
    assert "include_client_secret" not in flow_manager.create_flow_metadata.call_args.kwargs


@pytest.mark.asyncio
async def test_resolve_flow_returns_source_and_user_without_consuming() -> None:
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.return_value = {"flow_id": "flow", "security_token": "token"}
    flow_manager.get_flow.return_value = SimpleNamespace(server_id="source-123", user_id="user-1", state="state")
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=MagicMock(),
        client_factory=MagicMock(),
    )

    assert await service.resolve_flow("state") == SkillSyncFlow(source_id="source-123", user_id="user-1")
    flow_manager.get_flow.assert_awaited_once_with("flow")
    flow_manager.consume_flow.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_flow_raises_when_flow_missing() -> None:
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.return_value = {"flow_id": "flow", "security_token": "token"}
    flow_manager.get_flow.return_value = None
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=MagicMock(),
        client_factory=MagicMock(),
    )

    with pytest.raises(ValueError):
        await service.resolve_flow("state")


@pytest.mark.asyncio
async def test_resolve_flow_raises_when_state_does_not_match_flow() -> None:
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.return_value = {"flow_id": "flow", "security_token": "token"}
    flow_manager.get_flow.return_value = SimpleNamespace(server_id="source-123", state="the-real-state")
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=MagicMock(),
        client_factory=MagicMock(),
    )

    with pytest.raises(ValueError):
        await service.resolve_flow("a-forged-state")


@pytest.mark.asyncio
async def test_resolve_flow_propagates_malformed_state() -> None:
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.side_effect = ValueError("bad state")
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=MagicMock(),
        client_factory=MagicMock(),
    )

    with pytest.raises(ValueError):
        await service.resolve_flow("state")


@pytest.mark.asyncio
async def test_callback_consumes_state_and_stores_tokens() -> None:
    source = _source()
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.return_value = {"flow_id": "flow", "security_token": "token"}
    flow_manager.consume_flow.return_value = SimpleNamespace(
        server_id=str(source.id),
        user_id="000000000000000000000001",
        code_verifier="verifier",
    )
    response = Response(
        200,
        json={"access_token": "access", "refresh_token": "refresh", "expires_in": 3600},
        request=MagicMock(),
    )
    http_client = MagicMock()
    http_client.__aenter__.return_value = http_client
    http_client.post = AsyncMock(return_value=response)
    token_service = MagicMock()
    token_service.store_tokens = AsyncMock(return_value=True)
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        redis_client=FakeAsyncRedis(decode_responses=True),
        redis_key_prefix="test",
        token_service=token_service,
        client_factory=lambda: http_client,
    )

    user_id = await service.exchange_callback(
        source=source,
        user_id="000000000000000000000001",
        code="code",
        state="state",
        redirect_uri="https://registry.example/callback",
    )

    assert user_id == "000000000000000000000001"
    http_client.__aexit__.assert_awaited_once()
    token_service.store_tokens.assert_awaited_once()
    assert token_service.store_tokens.await_args.kwargs["tokens"].access_token == "access"
    assert token_service.store_tokens.await_args.kwargs["expected_config_revision"] == source.configRevision


@pytest.fixture
def callback_context() -> SimpleNamespace:
    source = _source()
    flow_manager = MagicMock(spec=FlowStateManager)
    flow_manager.decode_state.side_effect = FlowStateManager.decode_state
    state = FlowStateManager.encode_state("flow", "security-token")
    flow_manager.consume_flow.return_value = SimpleNamespace(
        server_id=str(source.id), user_id="user-1", code_verifier="verifier"
    )
    redis_client = FakeAsyncRedis(decode_responses=True)
    token_service = MagicMock()
    token_service.store_tokens = AsyncMock(return_value=True)
    http_client = MagicMock()
    http_client.__aenter__.return_value = http_client
    http_client.post = AsyncMock(return_value=Response(200, json={"access_token": "access"}, request=MagicMock()))
    service = SkillSyncOAuthService(
        flow_state_manager=flow_manager,
        token_service=token_service,
        client_factory=lambda: http_client,
        redis_client=redis_client,
        redis_key_prefix="test",
    )
    return SimpleNamespace(
        service=service,
        source=source,
        flow_manager=flow_manager,
        redis_client=redis_client,
        token_service=token_service,
        http_client=http_client,
        state=state,
        marker_key="test:skill_sync:oauth_completed:flow",
        marker_value=f"{hashlib.sha256(state.encode()).hexdigest()}:{source.id}",
    )


async def _exchange(ctx: SimpleNamespace, *, user_id: str = "user-1") -> str:
    return await ctx.service.exchange_callback(
        source=ctx.source,
        user_id=user_id,
        code="code",
        state=ctx.state,
        redirect_uri="https://registry.example/callback",
    )


async def test_callback_rechecks_owner_after_consume_before_exchange(callback_context: SimpleNamespace) -> None:
    ctx = callback_context
    with pytest.raises(ValueError, match="OAuth flow belongs to a different user"):
        await _exchange(ctx, user_id="user-2")

    ctx.flow_manager.consume_flow.assert_awaited_once_with("flow", ctx.state)
    ctx.http_client.__aenter__.assert_not_awaited()
    ctx.http_client.post.assert_not_awaited()
    ctx.token_service.store_tokens.assert_not_awaited()
    assert await ctx.redis_client.get(ctx.marker_key) is None


async def test_callback_records_completed_marker_after_storing_tokens(callback_context: SimpleNamespace) -> None:
    ctx = callback_context

    async def check_marker_before_token_save(**kwargs: object) -> bool:
        assert await ctx.redis_client.get(ctx.marker_key) is None
        return True

    ctx.token_service.store_tokens.side_effect = check_marker_before_token_save

    with patch.object(ctx.redis_client, "set", wraps=ctx.redis_client.set) as write_marker:
        user_id = await _exchange(ctx)

    assert user_id == "user-1"
    ctx.flow_manager.consume_flow.assert_awaited_once_with("flow", ctx.state)
    ctx.token_service.store_tokens.assert_awaited_once()
    write_marker.assert_called_once_with(ctx.marker_key, ctx.marker_value, ex=86400)
    assert await ctx.redis_client.get(ctx.marker_key) == ctx.marker_value
    assert ctx.state not in ctx.marker_value


@pytest.mark.parametrize(
    "failure", ["missing_flow", "github_error", "missing_token", "token_storage", "stale_revision"]
)
async def test_failed_exchange_does_not_record_completed_marker(
    callback_context: SimpleNamespace, failure: str
) -> None:
    ctx = callback_context
    if failure == "missing_flow":
        ctx.flow_manager.consume_flow.return_value = None
    elif failure == "token_storage":
        ctx.token_service.store_tokens.side_effect = RuntimeError("Storage unavailable")
    elif failure == "stale_revision":
        ctx.token_service.store_tokens.return_value = False
    else:
        payload = {"error": "bad_verification_code"} if failure == "github_error" else {}
        ctx.http_client.post.return_value = Response(200, json=payload, request=MagicMock())

    with pytest.raises(RuntimeError if failure == "token_storage" else ValueError):
        await _exchange(ctx)

    assert await ctx.redis_client.get(ctx.marker_key) is None
    if failure == "missing_flow":
        ctx.http_client.post.assert_not_awaited()
    if failure not in {"token_storage", "stale_revision"}:
        ctx.token_service.store_tokens.assert_not_awaited()


async def test_marker_write_failure_preserves_success(
    callback_context: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = callback_context
    with (
        patch.object(
            ctx.redis_client, "set", new_callable=AsyncMock, side_effect=RedisError(f"sensitive: {ctx.state}")
        ),
        caplog.at_level(logging.WARNING),
    ):
        assert await _exchange(ctx) == "user-1"

    ctx.token_service.store_tokens.assert_awaited_once()
    assert caplog.records
    assert ctx.state not in caplog.text
    assert "security-token" not in caplog.text


async def test_completed_flow_can_be_resolved_repeatedly_without_consuming_or_exchanging(
    callback_context: SimpleNamespace,
) -> None:
    ctx = callback_context
    await ctx.redis_client.set(ctx.marker_key, ctx.marker_value, ex=300)
    expires_at = await ctx.redis_client.pexpiretime(ctx.marker_key)

    for _ in range(2):
        assert await ctx.service.resolve_completed_source_id(ctx.state) == str(ctx.source.id)

    ctx.flow_manager.consume_flow.assert_not_awaited()
    ctx.http_client.post.assert_not_awaited()
    ctx.token_service.store_tokens.assert_not_awaited()
    assert await ctx.redis_client.get(ctx.marker_key) == ctx.marker_value
    assert await ctx.redis_client.pexpiretime(ctx.marker_key) == expires_at


@pytest.mark.parametrize("marker", [None, "", "malformed", "wrong-hash:source-123"])
async def test_missing_or_invalid_completed_marker_returns_none(
    callback_context: SimpleNamespace, marker: str | None
) -> None:
    ctx = callback_context
    if marker is not None:
        await ctx.redis_client.set(ctx.marker_key, marker)

    assert await ctx.service.resolve_completed_source_id(ctx.state) is None


async def test_completed_marker_rejects_different_state_for_same_flow(callback_context: SimpleNamespace) -> None:
    ctx = callback_context
    await ctx.redis_client.set(ctx.marker_key, ctx.marker_value)
    forged_state = FlowStateManager.encode_state("flow", "different-token")

    assert await ctx.service.resolve_completed_source_id(forged_state) is None


async def test_completed_marker_rejects_malformed_state_without_reading_redis(
    callback_context: SimpleNamespace,
) -> None:
    ctx = callback_context

    with patch.object(ctx.redis_client, "get", new_callable=AsyncMock) as read:
        assert await ctx.service.resolve_completed_source_id("garbage") is None
    read.assert_not_called()


async def test_marker_read_failure_returns_none(
    callback_context: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = callback_context
    with (
        patch.object(
            ctx.redis_client, "get", new_callable=AsyncMock, side_effect=RedisError(f"sensitive: {ctx.state}")
        ),
        caplog.at_level(logging.WARNING),
    ):
        assert await ctx.service.resolve_completed_source_id(ctx.state) is None

    assert caplog.records
    assert ctx.state not in caplog.text
    assert "security-token" not in caplog.text

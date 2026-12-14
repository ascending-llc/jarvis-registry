"""Unit tests for FlowStateManager — RFC 8707 resource indicator resolution (RC1)."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from registry_pkgs.oauth.errors import OAuthFlowStorageError
from registry_pkgs.oauth.flow_state_manager import FlowStateManager
from registry_pkgs.oauth.schemas import OAuthFlow, OAuthProtectedResourceMetadata


class TestCreateFlowMetadataResourceResolution:
    """Tests for resource_metadata population in create_flow_metadata.

    The resource URL is sourced (in order of precedence) from:
    1. oauth_config["resource"]
    2. oauth_config["additional_params"]["resource"]
    3. None — resource_metadata is left as None
    """

    def _base_oauth_config(self, **overrides) -> dict:
        config: dict = {
            "client_id": "test_client_id",
            "client_secret": "test_secret",
            "authorization_url": "https://example.com/oauth/authorize",
            "token_url": "https://example.com/oauth/token",
        }
        config.update(overrides)
        return config

    def _call(self, manager: FlowStateManager, oauth_config: dict):
        return manager.create_flow_metadata(
            server_name="test-server",
            server_path="/test",
            server_id="server_123",
            user_id="user_456",
            authorization_url="https://example.com/oauth/authorize",
            code_verifier="code_verifier_value",
            oauth_config=oauth_config,
            flow_id="flow_789",
            redirect_uri="https://example.com/api/v1/mcp/test/oauth/callback",
            endpoint_binding=None,
        )

    # ------------------------------------------------------------------
    # Happy-path: resource resolved
    # ------------------------------------------------------------------

    def test_resource_from_top_level_config_key(self, manager):
        """resource_metadata is set when oauth_config contains a top-level 'resource' key."""
        metadata = self._call(manager, self._base_oauth_config(resource="https://mcp.hubspot.com"))

        assert isinstance(metadata.resource_metadata, OAuthProtectedResourceMetadata)
        assert metadata.resource_metadata.resource == "https://mcp.hubspot.com"

    def test_resource_from_additional_params(self, manager):
        """resource_metadata is set when 'resource' is nested inside additional_params."""
        metadata = self._call(
            manager,
            self._base_oauth_config(additional_params={"resource": "https://mcp.example.com"}),
        )

        assert isinstance(metadata.resource_metadata, OAuthProtectedResourceMetadata)
        assert metadata.resource_metadata.resource == "https://mcp.example.com"

    def test_top_level_key_takes_precedence_over_additional_params(self, manager):
        """When both sources provide a resource URL, the top-level key wins."""
        config = self._base_oauth_config(
            resource="https://primary.example.com",
            additional_params={"resource": "https://secondary.example.com"},
        )
        metadata = self._call(manager, config)

        assert metadata.resource_metadata.resource == "https://primary.example.com"

    # ------------------------------------------------------------------
    # No resource configured
    # ------------------------------------------------------------------

    def test_resource_metadata_is_none_when_not_configured(self, manager):
        """resource_metadata is None when neither config source contains a resource URL."""
        metadata = self._call(manager, self._base_oauth_config())

        assert metadata.resource_metadata is None

    def test_resource_metadata_is_none_when_additional_params_empty(self, manager):
        """resource_metadata is None when additional_params exists but has no 'resource' key."""
        metadata = self._call(manager, self._base_oauth_config(additional_params={"some_other": "val"}))

        assert metadata.resource_metadata is None

    def test_resource_metadata_is_none_when_resource_is_empty_string(self, manager):
        """An empty-string resource is treated as falsy and results in None."""
        metadata = self._call(manager, self._base_oauth_config(resource=""))

        assert metadata.resource_metadata is None

    def test_endpoint_binding_is_recorded_on_flow_metadata(self, manager: FlowStateManager) -> None:
        metadata = manager.create_flow_metadata(
            server_name="test-server",
            server_path="/test",
            server_id="server_123",
            user_id="user_456",
            authorization_url="https://example.com/oauth/authorize",
            code_verifier="code_verifier_value",
            oauth_config=self._base_oauth_config(),
            flow_id="flow_789",
            redirect_uri="https://example.com/api/v1/mcp/test/oauth/callback",
            endpoint_binding="v1:abc123",
        )

        assert metadata.endpoint_binding == "v1:abc123"

    def test_endpoint_binding_is_a_required_keyword(self, manager: FlowStateManager) -> None:
        """Forgetting endpoint_binding must fail loudly, not create a flow whose tokens never match."""
        with pytest.raises(TypeError, match="endpoint_binding"):
            manager.create_flow_metadata(  # type: ignore[call-arg]
                server_name="test-server",
                server_path="/test",
                server_id="server_123",
                user_id="user_456",
                authorization_url="https://example.com/oauth/authorize",
                code_verifier="code_verifier_value",
                oauth_config=self._base_oauth_config(),
                flow_id="flow_789",
                redirect_uri="https://example.com/api/v1/mcp/test/oauth/callback",
            )

    def test_endpoint_binding_none_is_recorded_when_passed_explicitly(self, manager: FlowStateManager) -> None:
        metadata = self._call(manager, self._base_oauth_config())

        assert metadata.endpoint_binding is None


class TestConsumeFlow:
    @pytest.mark.asyncio
    async def test_redis_flow_is_returned_once(self, manager: FlowStateManager) -> None:
        flow = OAuthFlow(
            flow_id="flow-1",
            server_id="server-1",
            server_name="",
            user_id="user-1",
            code_verifier="verifier",
            state="state",
        )
        await manager._redis_storage.save_flow(flow)

        assert await manager.consume_flow(flow.flow_id, "state") == flow
        assert await manager.consume_flow(flow.flow_id, "state") is None

    @pytest.mark.asyncio
    async def test_redis_flow_is_not_consumed_for_mismatched_state(self, manager: FlowStateManager) -> None:
        flow = OAuthFlow(
            flow_id="flow-1",
            server_id="server-1",
            server_name="",
            user_id="user-1",
            code_verifier="verifier",
            state="expected-state",
        )
        await manager._redis_storage.save_flow(flow)

        assert await manager.consume_flow(flow.flow_id, "forged-state") is None
        assert await manager.get_flow(flow.flow_id) == flow


@pytest.mark.asyncio
async def test_initialize_reports_redis_ping_failure(manager: FlowStateManager, redis_client: FakeAsyncRedis) -> None:
    with (
        patch.object(redis_client, "ping", AsyncMock(side_effect=RedisConnectionError)),
        pytest.raises(RuntimeError, match="requires Redis"),
    ):
        await manager.initialize()


@pytest.mark.asyncio
async def test_storage_write_failure_propagates_without_memory(
    manager: FlowStateManager, redis_client: FakeAsyncRedis
) -> None:
    metadata = Mock(state="state", server_name="server")
    metadata.model_dump_json.return_value = "{}"
    with (
        patch.object(type(redis_client.pipeline()), "execute", side_effect=RedisConnectionError),
        pytest.raises(OAuthFlowStorageError, match="storage unavailable"),
    ):
        await manager.create_flow("u:s", "s", "u", "verifier", metadata)
    assert await manager.get_flow("u:s") is None

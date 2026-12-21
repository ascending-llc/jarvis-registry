"""MCP server request validation and response serialization."""

import json
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.server_api_schemas import (
    convert_to_detail,
    convert_to_list_item,
    flatten_custom_headers,
    mask_custom_headers,
)
from registry_pkgs.models.mcp_resource_capture import RESOURCE_CAPTURE_KEY, create_resource_capture
from registry_pkgs.models.mcp_server_oauth import RegistryOAuthClient, RegistryOAuthState
from registry_pkgs.testing.federation_metadata import make_agentcore_mcp_metadata

AS_METADATA = {
    "issuer": "https://auth.atlassian.com/tenant",
    "authorization_endpoint": "https://auth.atlassian.com/authorize",
    "token_endpoint": "https://auth.atlassian.com/oauth/token",
    "registration_endpoint": "https://auth.atlassian.com/tenant/dcr/register",
}


def _server(registry_oauth: RegistryOAuthState | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=PydanticObjectId(),
        serverName="atlassian",
        path="/atlassian",
        tags=[],
        federationRefId=None,
        federationMetadata=None,
        numTools=0,
        numStars=0,
        author=None,
        lastConnected=None,
        lastError=None,
        errorMessage=None,
        createdAt=datetime.now(UTC),
        updatedAt=datetime.now(UTC),
        registryDisabledTools=[],
        config={
            "url": "https://mcp.atlassian.com/v2/mcp",
            "requiresOAuth": True,
            # Legacy plaintext copy written by old pods; must never be returned.
            "oauthMetadata": {"issuer": "https://auth.atlassian.com", "client_secret": "legacy-plaintext-secret"},
        },
        registryOAuth=registry_oauth,
    )


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
@pytest.mark.parametrize(
    ("ref_id", "metadata", "expected"),
    [
        (None, None, None),
        ("0123456789abcdef01234567", None, {"id": "0123456789abcdef01234567", "providerType": None}),
        (None, make_agentcore_mcp_metadata(), {"id": None, "providerType": "aws_agentcore"}),
        (
            "0123456789abcdef01234567",
            make_agentcore_mcp_metadata(),
            {"id": "0123456789abcdef01234567", "providerType": "aws_agentcore"},
        ),
    ],
)
def test_federation_in_server_response(convert, ref_id, metadata, expected) -> None:
    server = _server(None)
    server.federationRefId = PydanticObjectId(ref_id) if ref_id else None
    server.federationMetadata = metadata

    assert convert(server).model_dump(mode="json")["federation"] == expected


def _state() -> RegistryOAuthState:
    return RegistryOAuthState(
        revision="rev-1",
        serverUrl="https://mcp.atlassian.com/v2/mcp",
        resource="https://mcp.atlassian.com/v2/mcp",
        issuer=AS_METADATA["issuer"],
        authorizationServerMetadata=AS_METADATA,
        scope="read:me",
        discoveredAt=datetime.now(UTC),
        client=RegistryOAuthClient(
            clientId="client-1",
            clientSecret="encrypted-registry-secret",
            redirectUri="http://localhost/api/v1/mcp/atlassian/oauth/callback",
            tokenEndpointAuthMethod="client_secret_post",
            registeredAt=datetime.now(UTC),
        ),
    )


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
def test_oauth_metadata_built_from_registry_oauth(convert) -> None:
    response = convert(_server(_state()))

    assert response.oauthMetadata == {
        "issuer": AS_METADATA["issuer"],
        "authorizationEndpoint": AS_METADATA["authorization_endpoint"],
        "tokenEndpoint": AS_METADATA["token_endpoint"],
        "registrationEndpoint": AS_METADATA["registration_endpoint"],
        "resource": "https://mcp.atlassian.com/v2/mcp",
    }


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
def test_no_client_secret_anywhere(convert) -> None:
    dumped = json.dumps(convert(_server(_state())).model_dump(mode="json", by_alias=True))

    assert "legacy-plaintext-secret" not in dumped
    assert "encrypted-registry-secret" not in dumped
    assert "clientSecret" not in dumped and "client_secret" not in dumped
    assert "client-1" not in dumped


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
def test_oauth_metadata_none_without_registry_oauth(convert) -> None:
    assert convert(_server(None)).oauthMetadata is None


def _apikey_server() -> SimpleNamespace:
    """A server whose config.apiKey is stored in snake_case (post-AS-1953)."""
    server = _server(None)
    server.config = {
        "url": "https://mcp.example.com",
        "apiKey": {
            "source": "admin",
            "authorization_type": "custom",
            "custom_header": "Authorization",
            "key": "ApiKey plaintext-secret",
        },
    }
    return server


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
def test_apikey_returned_camel_case_and_masked(convert) -> None:
    """Snake_case stored apiKey is returned camelCase, with the key masked."""
    api_key = convert(_apikey_server()).apiKey

    assert api_key["authorizationType"] == "custom"
    assert api_key["customHeader"] == "Authorization"
    assert "authorization_type" not in api_key
    assert "custom_header" not in api_key
    assert api_key["key"].startswith("************")
    assert api_key["key"].endswith("secret")


def test_flatten_custom_headers_preserves_values_and_uses_last_entry() -> None:
    headers = [{"X-A": "old", "X-B": "b"}, {"X-A": ["one", "two"]}]
    assert flatten_custom_headers(headers) == {"X-A": ["one", "two"], "X-B": "b"}
    assert mask_custom_headers(headers) == {"X-A": "********", "X-B": "********"}


@pytest.mark.parametrize("headers", [None, {}, [], "invalid"])
def test_empty_custom_headers(headers: object) -> None:
    assert flatten_custom_headers(headers) == {}
    assert mask_custom_headers(headers) is None


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
@pytest.mark.parametrize("federated_shape", [False, True])
def test_only_owners_see_custom_header_values(convert: Callable, federated_shape: bool) -> None:
    server = _server(None)
    values = {"X-Region": "US", "X-Features": ["one", "two"]}
    server.config["headers"] = [{"X-Region": "old"}, values] if federated_shape else values
    original = deepcopy(server.config)

    for permissions in (None, ResourcePermissions(VIEW=True), ResourcePermissions(VIEW=True, EDIT=True)):
        response = convert(server, acl_permission=permissions).model_dump(mode="json")
        assert response["headers"] == {"X-Region": "********", "X-Features": "********"}

    assert convert(server, acl_permission=ResourcePermissions(SHARE=True)).headers == values
    assert server.config == original


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
@pytest.mark.parametrize("headers", [None, {}, []])
def test_no_custom_headers_returns_null(convert: Callable, headers: object) -> None:
    server = _server(None)
    server.config["headers"] = headers
    for share in (False, True):
        response = convert(server, acl_permission=ResourcePermissions(VIEW=True, SHARE=share))
        assert response.model_dump(mode="json")["headers"] is None


@pytest.mark.parametrize("transport", ["streamable-http", "sse", "stdio"])
def test_connection_transport_parses_enum_and_preserves_wire_value(transport: str) -> None:
    from registry.core.mcp_config import MCPTransport
    from registry.schemas.server_api_schemas import ServerConnectionTestRequest

    request = ServerConnectionTestRequest(url="https://example.com/mcp", transport=transport)
    assert isinstance(request.transport, MCPTransport)
    assert request.model_dump(mode="json")["transport"] == transport


def test_connection_transport_rejects_unknown_values() -> None:
    from pydantic import ValidationError

    from registry.schemas.server_api_schemas import ServerConnectionTestRequest

    with pytest.raises(ValidationError, match="transport"):
        ServerConnectionTestRequest(url="https://example.com/mcp", transport="invalid")


@pytest.mark.parametrize("transport", ["http", ""])
def test_connection_transport_accepts_streamable_http_aliases(transport: str) -> None:
    from registry.core.mcp_config import MCPTransport
    from registry.schemas.server_api_schemas import ServerConnectionTestRequest

    request = ServerConnectionTestRequest(url="https://example.com/mcp", transport=transport)
    assert request.transport is MCPTransport.STREAMABLE_HTTP


_TEMPLATES = [
    {"uriTemplate": "repo://{name}", "name": "repo", "description": None, "mimeType": None, "annotations": None}
]


@pytest.mark.parametrize(
    ("oauth", "expected_resources"),
    [(True, []), (False, [{"uri": "file:///a"}])],
)
def test_detail_returns_templates_and_hides_oauth_resources(oauth, expected_resources) -> None:
    server = _server(None)
    server.config["requiresOAuth"] = oauth
    server.config["resources"] = [{"uri": "file:///a"}]
    server.config["resourceTemplates"] = _TEMPLATES
    server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config["resources"])

    detail = convert_to_detail(server).model_dump(by_alias=True)

    assert detail["resourceTemplates"] == _TEMPLATES
    assert detail["resources"] == expected_resources


def test_detail_resource_templates_default_to_empty() -> None:
    assert convert_to_detail(_server(None)).resourceTemplates == []


def test_legacy_oauth_resources_stay_hidden_after_switch_to_shared_credentials() -> None:
    from registry.schemas.server_api_schemas import ServerUpdateRequest
    from registry.services.server_service import _update_config_from_request

    server = _server(None)
    server.config["resources"] = [{"uri": "private://alice/salary"}]
    assert convert_to_detail(server).resources == []
    server.config = _update_config_from_request(server.config, ServerUpdateRequest(oauth=None, requiresOauth=False))
    assert server.config["resources"] == []
    assert convert_to_detail(server).resources == []
    server.config["resources"] = [{"uri": "shared://public"}]
    # An unsigned list (including one written by an old pod) is still hidden.
    assert convert_to_detail(server).resources == []
    server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config["resources"])
    assert convert_to_detail(server).resources == [{"uri": "shared://public"}]


@pytest.mark.parametrize(
    "update",
    [
        {"url": "https://other.test/mcp"},
        {"type": "sse"},
        {"apiKey": {"key": "new"}},
        {"headers": {"X-Auth": "new"}},
        {"requiresOauth": True},
    ],
)
def test_auth_or_endpoint_edit_clears_capture_before_new_credentials_are_used(update: dict) -> None:
    from registry.schemas.server_api_schemas import ServerUpdateRequest
    from registry.services.server_service import _update_config_from_request

    config = {
        "url": "https://example.test/mcp",
        "type": "streamable-http",
        "apiKey": {"key": "old"},
        "resources": [{"uri": "files://old"}],
    }
    config[RESOURCE_CAPTURE_KEY] = create_resource_capture(config, config["resources"])
    updated = _update_config_from_request(config, ServerUpdateRequest(**update))
    assert updated["resources"] == []
    assert RESOURCE_CAPTURE_KEY not in updated


@pytest.mark.parametrize(
    "reserved_key",
    [
        "state",
        "STATE",
        "code_challenge",
        "codeChallenge",
        "code_challenge_method",
        "codeChallengeMethod",
        "redirect_uri",
        "Redirect_Uri",
        "redirectUri",
        "client_id",
        "clientId",
        "response_type",
        "responseType",
    ],
)
@pytest.mark.parametrize(
    "container_key", ["additionalParams", "additional_params", "AdditionalParams", "ADDITIONAL_PARAMS"]
)
def test_oauth_additional_params_rejects_reserved_keys(reserved_key: str, container_key: str) -> None:
    from pydantic import ValidationError

    from registry.schemas.server_api_schemas import ServerCreateRequest, ServerUpdateRequest

    oauth_payload = {container_key: {reserved_key: "injected"}}
    with pytest.raises(ValidationError, match="reserved parameter"):
        ServerCreateRequest(title="Srv", path="/srv", oauth=oauth_payload)
    with pytest.raises(ValidationError, match="reserved parameter"):
        ServerUpdateRequest(oauth=oauth_payload)


def test_oauth_additional_params_allows_non_reserved_keys() -> None:
    from registry.schemas.server_api_schemas import ServerCreateRequest, ServerUpdateRequest

    oauth_payload = {"additionalParams": {"prompt": "consent", "audience": "https://api.example"}}
    created = ServerCreateRequest(title="Srv", path="/srv", oauth=oauth_payload)
    updated = ServerUpdateRequest(oauth=oauth_payload)
    assert created.oauth == oauth_payload
    assert updated.oauth == oauth_payload


_AUTH_URL = "https://auth.example/authorize"
_TOKEN_URL = "https://auth.example/token"


@pytest.mark.parametrize(
    ("oauth", "missing"),
    [
        ({"clientId": "cid", "clientSecret": "secret"}, "authorizationUrl, tokenUrl"),
        ({"clientId": "cid", "authorizationUrl": _AUTH_URL}, "tokenUrl"),
        ({"clientId": "cid", "authorizationUrl": _AUTH_URL, "tokenUrl": "  "}, "tokenUrl"),
        ({"client_id": "cid", "token_url": _TOKEN_URL, "authorization_url": None}, "authorizationUrl"),
    ],
    ids=["confidential-no-endpoints", "missing-token-url", "blank-token-url", "snake-case-null-auth-url"],
)
def test_create_rejects_static_client_without_pinned_endpoints(oauth: dict, missing: str) -> None:
    from pydantic import ValidationError

    from registry.schemas.server_api_schemas import ServerCreateRequest

    with pytest.raises(ValidationError, match=f"OAuth configs with a clientId must include {missing} \\["):
        ServerCreateRequest(title="Srv", path="/srv", oauth=oauth)


def test_create_rejects_public_static_client_without_pinned_endpoints() -> None:
    """No secret still means authorization codes go to the token endpoint, so the check keys on clientId."""
    from pydantic import ValidationError

    from registry.schemas.server_api_schemas import ServerCreateRequest

    with pytest.raises(ValidationError, match="must include authorizationUrl, tokenUrl"):
        ServerCreateRequest(title="Srv", path="/srv", oauth={"clientId": "public-client", "scope": "read"})


@pytest.mark.parametrize(
    "oauth",
    [
        {"clientId": "cid", "clientSecret": "secret", "authorizationUrl": _AUTH_URL, "tokenUrl": _TOKEN_URL},
        {"clientId": "public-client", "authorizationUrl": _AUTH_URL, "tokenUrl": _TOKEN_URL},
        {"scope": "read"},
        {"clientId": "", "scope": "read"},
    ],
    ids=["confidential-pinned", "public-pinned", "dcr", "dcr-empty-client-id"],
)
def test_create_accepts_pinned_static_client_and_dcr(oauth: dict) -> None:
    from registry.schemas.server_api_schemas import ServerCreateRequest

    assert ServerCreateRequest(title="Srv", path="/srv", oauth=oauth).oauth == oauth


def test_update_request_defers_static_client_check_to_merged_config() -> None:
    """A partial PATCH body is checked after merging with the stored config, not on its own."""
    from registry.schemas.server_api_schemas import ServerUpdateRequest

    assert ServerUpdateRequest(oauth={"clientId": "cid"}).oauth == {"clientId": "cid"}

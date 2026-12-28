import pytest
from a2a.types import AgentCapabilities, AgentCard
from beanie import PydanticObjectId
from pydantic import ValidationError

from registry.schemas.a2a_agent_api_schemas import (
    AgentCreateRequest,
    AgentUpdateRequest,
    convert_to_detail,
    convert_to_list_item,
)
from registry_pkgs.models.a2a_agent import A2AAgent
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata, make_azure_foundry_metadata

_MAX_LENGTH_URL = "https://example.invalid/".ljust(2083, "a")
_AGENTCORE_URL = (
    "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
    "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A123456789012%3Aruntime%2Fa/invocations?qualifier=DEFAULT"
)


@pytest.mark.parametrize("model", [AgentCreateRequest, AgentUpdateRequest])
@pytest.mark.parametrize(
    ("url", "error_type"),
    [
        pytest.param(_MAX_LENGTH_URL + "a", "url_too_long", id="2084-characters"),
        ("ftp://agent.example.com", "url_scheme"),
        ("agent.example.com", "url_parsing"),
        ("https://", "url_parsing"),
    ],
)
def test_agent_request_rejects_invalid_url(
    model: type[AgentCreateRequest | AgentUpdateRequest], url: str, error_type: str
) -> None:
    with pytest.raises(ValidationError) as exc:
        model(path="agent", title="Agent", type="jsonrpc", url=url)

    (error,) = exc.value.errors()
    assert error["loc"] == ("url",)
    assert error["type"] == error_type


@pytest.mark.parametrize("model", [AgentCreateRequest, AgentUpdateRequest])
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param(_MAX_LENGTH_URL, _MAX_LENGTH_URL, id="2083-characters"),
        ("http://my-agent:8080", "http://my-agent:8080/"),
        ("http://svc.ns.svc.cluster.local:8080/a2a/", "http://svc.ns.svc.cluster.local:8080/a2a/"),
        pytest.param(_AGENTCORE_URL, _AGENTCORE_URL, id="agentcore"),
        ("https://agent.example.com/a\nb", "https://agent.example.com/ab"),
    ],
)
def test_agent_request_normalizes_url(
    model: type[AgentCreateRequest | AgentUpdateRequest], url: str, expected: str
) -> None:
    data = model(path="agent", title="Agent", type="jsonrpc", url=url)
    assert str(data.url) == expected


def test_agent_update_url_is_optional() -> None:
    assert AgentUpdateRequest().url is None
    assert AgentUpdateRequest(url=None).url is None


@pytest.mark.parametrize("convert", [convert_to_list_item, convert_to_detail])
@pytest.mark.parametrize(
    ("ref_id", "metadata", "expected"),
    [
        (None, None, None),
        ("0123456789abcdef01234567", None, {"id": "0123456789abcdef01234567", "providerType": None}),
        (None, make_azure_foundry_metadata(), {"id": None, "providerType": "azure_ai_foundry"}),
        (
            "0123456789abcdef01234567",
            make_azure_foundry_metadata(),
            {"id": "0123456789abcdef01234567", "providerType": "azure_ai_foundry"},
        ),
        (
            "0123456789abcdef01234567",
            make_agentcore_a2a_metadata(),
            {"id": "0123456789abcdef01234567", "providerType": "aws_agentcore"},
        ),
    ],
)
def test_federation_in_agent_response(convert, ref_id, metadata, expected) -> None:
    agent = A2AAgent.model_construct(
        id=PydanticObjectId(),
        author=PydanticObjectId(),
        path="agent",
        card=AgentCard(
            name="Agent",
            description="Test agent",
            url="https://example.test/agent",
            version="1",
            capabilities=AgentCapabilities(),
            default_input_modes=["text"],
            default_output_modes=["text"],
            skills=[],
        ),
        federationRefId=PydanticObjectId(ref_id) if ref_id else None,
        federationMetadata=metadata,
    )

    assert convert(agent, 0).model_dump(mode="json")["federation"] == expected

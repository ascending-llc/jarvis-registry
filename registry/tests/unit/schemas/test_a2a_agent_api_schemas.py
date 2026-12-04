import pytest
from a2a.types import AgentCapabilities, AgentCard
from beanie import PydanticObjectId

from registry.schemas.a2a_agent_api_schemas import convert_to_detail, convert_to_list_item
from registry_pkgs.models.a2a_agent import A2AAgent
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata, make_azure_foundry_metadata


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

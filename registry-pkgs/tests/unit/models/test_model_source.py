import pytest
from pydantic import TypeAdapter, ValidationError

from registry_pkgs.models.enums import ModelSourceMode, ModelSourceProviderType
from registry_pkgs.models.model_source import (
    AwsBedrockModelConfig,
    AzureOpenAIModelConfig,
    ModelSource,
    ModelSourceProviderConfig,
)

_config_adapter = TypeAdapter(ModelSourceProviderConfig)


def test_bedrock_config_parses_from_discriminator() -> None:
    config = _config_adapter.validate_python(
        {
            "providerType": "aws_bedrock",
            "awsRegion": "us-east-1",
            "modelIdOrArn": "anthropic.claude-3-5-sonnet",
            "baseModelId": "anthropic.claude-3-5-sonnet",
        }
    )
    assert isinstance(config, AwsBedrockModelConfig)
    assert config.providerType == ModelSourceProviderType.AWS_BEDROCK


def test_azure_config_parses_from_discriminator() -> None:
    config = _config_adapter.validate_python(
        {
            "providerType": "azure_openai",
            "endpoint": "https://acme.openai.azure.com",
            "deploymentName": "gpt4o-prod",
            "baseModelId": "gpt-4o",
            "apiVersion": "2024-10-21",
        }
    )
    assert isinstance(config, AzureOpenAIModelConfig)
    assert config.apiKeyEncrypted is None


def test_config_round_trips_through_serialized_form() -> None:
    """A stored (JSON-dumped) config re-parses back into the correct typed variant."""
    original = _config_adapter.validate_python(
        {
            "providerType": "azure_openai",
            "endpoint": "https://acme.openai.azure.com",
            "deploymentName": "d",
            "baseModelId": "gpt-4o",
            "apiVersion": "2024-10-21",
            "apiKeyEncrypted": "iv:ciphertext",
        }
    )
    reparsed = _config_adapter.validate_python(original.model_dump(mode="json"))
    assert isinstance(reparsed, AzureOpenAIModelConfig)
    assert reparsed.apiKeyEncrypted == "iv:ciphertext"


def test_unknown_provider_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _config_adapter.validate_python({"providerType": "vertex_ai", "region": "x"})


def test_bedrock_requires_base_model_id() -> None:
    with pytest.raises(ValidationError):
        _config_adapter.validate_python({"providerType": "aws_bedrock", "awsRegion": "us-east-1", "modelIdOrArn": "m"})


def test_model_source_defaults() -> None:
    source = ModelSource.model_construct(
        displayName="Claude Sonnet",
        mode=ModelSourceMode.CHAT,
        providerConfig=AwsBedrockModelConfig(
            awsRegion="us-east-1",
            modelIdOrArn="anthropic.claude-3-5-sonnet",
            baseModelId="anthropic.claude-3-5-sonnet",
        ),
    )
    assert source.tags == []
    assert source.deletedAt is None
    assert source.description is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_ts", "frozen_now"),
    [
        # Same exact millisecond as loaded BSON timestamp
        (
            pytest.param(
                "2026-06-01T12:00:00.123000+00:00",
                "2026-06-01T12:00:00.123000+00:00",
                id="exact-same-timestamp",
            )
        ),
        # Later microsecond within the same BSON millisecond (would truncate to identical BSON date)
        (
            pytest.param(
                "2026-06-01T12:00:00.123000+00:00",
                "2026-06-01T12:00:00.123999+00:00",
                id="same-bson-millisecond",
            )
        ),
        # Naive previous timestamp (e.g. non-tz-aware driver)
        (
            pytest.param(
                "2026-06-01T12:00:00.123000",
                "2026-06-01T12:00:00.123500+00:00",
                id="naive-previous-same-millisecond",
            )
        ),
    ],
)
async def test_update_timestamps_advances_at_least_one_millisecond_when_clock_frozen(
    monkeypatch: pytest.MonkeyPatch,
    previous_ts: str,
    frozen_now: str,
) -> None:
    """BSON dates truncate to milliseconds; update_timestamps must advance by >=1ms so guarded_set cannot be bypassed."""
    from datetime import UTC, datetime, timedelta

    from registry_pkgs.models import model_source as model_source_module

    loaded = datetime.fromisoformat(previous_ts)
    fixed = datetime.fromisoformat(frozen_now)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr(model_source_module, "datetime", _FrozenDatetime)

    source = ModelSource.model_construct(
        displayName="Claude Sonnet",
        mode=ModelSourceMode.CHAT,
        providerConfig=AwsBedrockModelConfig(
            awsRegion="us-east-1",
            modelIdOrArn="anthropic.claude-3-5-sonnet",
            baseModelId="anthropic.claude-3-5-sonnet",
        ),
        updatedAt=loaded,
    )

    await source.update_timestamps()

    loaded_utc = loaded if loaded.tzinfo is not None else loaded.replace(tzinfo=UTC)
    assert source.updatedAt >= loaded_utc + timedelta(milliseconds=1)
    assert int(source.updatedAt.timestamp() * 1000) > int(loaded_utc.timestamp() * 1000)

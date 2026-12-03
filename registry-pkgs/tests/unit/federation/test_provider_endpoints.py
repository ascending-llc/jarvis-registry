import pytest

from registry_pkgs.federation.provider_endpoints import (
    is_agentcore_runtime_url,
    is_foundry_request_url,
    validate_foundry_project_endpoint,
)

_FOUNDRY = "acc.services.ai.azure.com"
_AGENTCORE = "bedrock-agentcore.us-east-1.amazonaws.com"


@pytest.mark.parametrize("host", [_FOUNDRY, "account-1.services.ai.azure.com", _FOUNDRY.upper() + ":443"])
@pytest.mark.parametrize("path", ["/api/projects/test", "/api/projects/test/"])
def test_valid_project_endpoint(host, path):
    endpoint = f"https://{host}{path}"
    assert validate_foundry_project_endpoint(f" {endpoint} ") == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        f"http://{_FOUNDRY}/api/projects/test",
        f"https://{_FOUNDRY}:8443/api/projects/test",
        f"https://{_FOUNDRY}:invalid/api/projects/test",
        f"https://user:password@{_FOUNDRY}/api/projects/test",
        "https://services.ai.azure.com/api/projects/test",
        f"https://extra.{_FOUNDRY}/api/projects/test",
        f"https://{_FOUNDRY}.example.com/api/projects/test",
        "https://-acc.services.ai.azure.com/api/projects/test",
        "https://acc-.services.ai.azure.com/api/projects/test",
        f"https://{_FOUNDRY}/other/test",
        f"https://{_FOUNDRY}/api/projects/",
        f"https://{_FOUNDRY}/api/projects/test/agents",
        f"https://{_FOUNDRY}/api/projects/test?x=1",
        f"https://{_FOUNDRY}/api/projects/test#ref",
        f"https://{_FOUNDRY}/api/projects/test?",
        f"https://{_FOUNDRY}/api/projects/test#",
    ],
)
def test_invalid_project_endpoint(endpoint):
    with pytest.raises(ValueError, match="providerConfig.projectEndpoint"):
        validate_foundry_project_endpoint(endpoint)


@pytest.mark.parametrize(
    ("check", "host"), [(is_foundry_request_url, _FOUNDRY), (is_agentcore_runtime_url, _AGENTCORE)]
)
def test_runtime_endpoint_authority(check, host):
    assert check(f"https://{host.upper()}:443/agents/runtime?qualifier=DEFAULT")
    assert check(f"https://{host}:0443/agents/runtime")
    for invalid in (
        "",
        "https://[invalid",
        "https://other.example.com/path",
        f"http://{host}/path",
        f"https://user@{host}/path",
        f"https://{host}:8443/path",
        f"https://{host}:invalid/path",
        f"https://{host}:/path",
        f"https://{host}.example.com/path",
        f"https://extra.{host}/path",
    ):
        assert not check(invalid), invalid

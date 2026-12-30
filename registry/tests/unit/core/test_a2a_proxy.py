import itertools
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from registry.core.a2a_proxy import A2AProxyClientRegistry, A2AProxyPathError, build_http_json_target_url
from registry_pkgs.core import a2a_http
from registry_pkgs.core.a2a_http import AsyncClient, MockTransport, Request, Response
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import A2ARedirectRefusedError
from registry_pkgs.core.jwt_utils import decode_jwt_unverified
from registry_pkgs.federation.provider_endpoints import AgentCoreHostNotAllowedError
from registry_pkgs.models.federation import AgentCoreRuntimeJwtConfig

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_RUNTIME_URL = "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/test/invocations"
_PRIVATE_KEY = _RSA_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.TraditionalOpenSSL,
    encryption_algorithm=serialization.NoEncryption(),
).decode("utf-8")


def _jwt_signing_config() -> JwtSigningConfig:
    return JwtSigningConfig(
        jwt_private_key=_PRIVATE_KEY,
        jwt_issuer="https://registry.test",
        jwt_self_signed_kid="a2a-proxy-test-key",
        jwt_audience="jarvis-services",
    )


def _runtime_jwt_config(
    *,
    issuer_host: str = "issuer-one.example.com",
    audience: str = "audience-one",
) -> AgentCoreRuntimeJwtConfig:
    return AgentCoreRuntimeJwtConfig(
        discoveryUrl=f"https://{issuer_host}/.well-known/openid-configuration",
        audiences=[audience],
    )


def _signed_claims(client: AsyncClient) -> dict:
    request = Request("POST", _RUNTIME_URL)
    authed_request = next(client.auth.auth_flow(request))
    token = authed_request.headers["Authorization"].split(" ", 1)[1]
    return decode_jwt_unverified(token)


@pytest.fixture
async def registry() -> AsyncIterator[A2AProxyClientRegistry]:
    registry = A2AProxyClientRegistry(jwt_signing_config=_jwt_signing_config(), jwt_subject="jarvis-registry")
    try:
        yield registry
    finally:
        await registry.close()


async def test_agentcore_auth_checks_each_target_and_only_signs_on_demand(registry: A2AProxyClientRegistry) -> None:
    other_url = "https://other.example.com/runtime"
    send = MagicMock(side_effect=[Response(200), Response(200)])
    with (
        patch("registry.core.a2a_proxy.guarded_a2a_transport", return_value=MockTransport(send)),
        patch("registry.core.a2a_proxy.mint_agentcore_runtime_jwt", return_value="runtime-token") as sign,
    ):
        first = registry.get("agent-one", agentcore_jwt=True)
        with pytest.raises(AgentCoreHostNotAllowedError, match="other.example.com"):
            await first.get(other_url)
        sign.assert_not_called()
        send.assert_not_called()

        await first.get(_RUNTIME_URL)
        second = registry.get("agent-one", agentcore_jwt=True)
        await second.get(_RUNTIME_URL)
        with pytest.raises(AgentCoreHostNotAllowedError):
            await second.get(other_url)
        sign.assert_called_once()
        assert send.call_count == 2
        assert send.call_args.args[0].headers["Authorization"] == "Bearer runtime-token"


async def test_agentcore_refuses_redirect_off_provider_origin(registry: A2AProxyClientRegistry) -> None:
    send = MagicMock(return_value=Response(307, headers={"Location": "https://other.example.com/runtime"}))
    with patch("registry.core.a2a_proxy.guarded_a2a_transport", return_value=MockTransport(send)):
        client = registry.get("agent-one", agentcore_jwt=True)
        with pytest.raises(A2ARedirectRefusedError):
            await client.get(_RUNTIME_URL)

    send.assert_called_once()
    assert str(send.call_args.args[0].url) == _RUNTIME_URL
    assert "Authorization" in send.call_args.args[0].headers


@pytest.mark.parametrize("agentcore_jwt", [False, True], ids=["plain", "agentcore"])
async def test_calls_share_pool_and_auth_but_isolate_cookies(
    registry: A2AProxyClientRegistry, agentcore_jwt: bool
) -> None:
    url = _RUNTIME_URL if agentcore_jwt else "https://agent.example.com/a2a"
    config = _runtime_jwt_config() if agentcore_jwt else None
    send = MagicMock(side_effect=[Response(200, headers={"Set-Cookie": "session=first; Path=/"}), Response(200)])
    pool = MockTransport(send)
    with patch("registry.core.a2a_proxy.guarded_a2a_transport", return_value=pool) as build:
        first = registry.get("agent-one", agentcore_jwt=agentcore_jwt, runtime_jwt_config=config)
        await first.post(url)
        second = registry.get("agent-one", agentcore_jwt=agentcore_jwt, runtime_jwt_config=config)
        await second.post(url)

    build.assert_called_once_with(limits=registry._limits)
    assert first is not second
    assert first._transport.transport is second._transport.transport is pool
    assert second.timeout == a2a_http.Timeout(30.0, read=60.0)
    assert first.auth is second.auth
    assert (first.auth is not None) is agentcore_jwt
    assert first.cookies["session"] == "first"
    assert [call.args[0].headers.get("cookie") for call in send.call_args_list] == [None, None]


async def test_changed_runtime_config_replaces_auth_only_for_new_calls(registry: A2AProxyClientRegistry) -> None:
    first_config = _runtime_jwt_config(issuer_host="issuer-one.example.com", audience="audience-one")
    second_config = _runtime_jwt_config(issuer_host="issuer-two.example.com", audience="audience-two")

    first = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=first_config)
    second = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=second_config)
    assert second is not first
    assert second.auth is not first.auth
    assert second._transport.transport is first._transport.transport

    first_claims = _signed_claims(first)
    second_claims = _signed_claims(second)
    assert first_claims["iss"] == "https://issuer-one.example.com"
    assert first_claims["aud"] == "audience-one"
    assert second_claims["iss"] == "https://issuer-two.example.com"
    assert second_claims["aud"] == "audience-two"


async def test_close_closes_each_agent_pool_once(registry: A2AProxyClientRegistry) -> None:
    first_pool, second_pool = AsyncMock(spec=a2a_http.AsyncBaseTransport), AsyncMock(spec=a2a_http.AsyncBaseTransport)
    with patch("registry.core.a2a_proxy.guarded_a2a_transport", side_effect=[first_pool, second_pool]):
        await registry.get("one").aclose()
        registry.get("one", agentcore_jwt=True)
        registry.get("two")

    first_pool.aclose.assert_not_awaited()
    await registry.close()
    await registry.close()
    first_pool.aclose.assert_awaited_once()
    second_pool.aclose.assert_awaited_once()


async def test_close_releases_other_agent_pools_before_propagating_failure(registry: A2AProxyClientRegistry) -> None:
    first = AsyncMock(spec=a2a_http.AsyncBaseTransport)
    second = AsyncMock(spec=a2a_http.AsyncBaseTransport)
    first.aclose.side_effect = OSError("agent pool close failed")
    with patch("registry.core.a2a_proxy.guarded_a2a_transport", side_effect=[first, second]):
        registry.get("one")
        registry.get("two")

    with pytest.raises(OSError, match="agent pool close failed"):
        await registry.close()

    second.aclose.assert_awaited_once()
    await registry.close()
    first.aclose.assert_awaited_once()
    second.aclose.assert_awaited_once()


_FOUNDRY_BASE_URL = "https://acct.services.ai.azure.com/api/projects/p1/agents/a1/endpoint/protocols/a2a"
_AGENTCORE_BASE_URL = (
    "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
    "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A123456789012%3Aruntime%2Fa/invocations"
)
_TEST_UUID = "550e8400-e29b-41d4-a716-446655440000"
_ACCEPTED_HTTP_JSON_PATHS = [
    "v1/message:send",
    "v1/message:stream",
    "v1/tasks",
    f"v1/tasks/{_TEST_UUID}",
    f"v1/tasks/{_TEST_UUID}:cancel",
    f"v1/tasks/{_TEST_UUID}:subscribe",
    f"v1/tasks/{_TEST_UUID}/pushNotificationConfigs/cfg-1",
    "v1/card",
    "message:send",
    f"tasks/{_TEST_UUID}",
    "tenant-a/message:send",
]
_REJECTED_HTTP_JSON_PATHS = [
    "..",
    ".",
    "../../../../agents/other",
    "v1/tasks/a/../../x",
    "%2e%2e/x",
    "%2E%2E/x",
    ".%2e/x",
    "..;/x",
    "..\\x",
    "a%2Fb",
    "%252e",
    "",
    "/v1/card",
    "v1//card",
    "v1/ca\x00rd",
    "v1/cärd",
    "v1/ca rd",
]
_COMBINATORIAL_TOKENS = (
    ".",
    "..",
    "%2e",
    "%2E",
    ".%2e",
    ";",
    "\\",
    "%2F",
    "%",
    "a",
    "v1",
    "message:send",
    "",
    "\x00",
)


@pytest.mark.parametrize(
    "base_url",
    [
        _FOUNDRY_BASE_URL,
        f"{_FOUNDRY_BASE_URL}/",
        _AGENTCORE_BASE_URL,
        f"{_AGENTCORE_BASE_URL}/",
    ],
    ids=["foundry", "foundry-trailing-slash", "agentcore", "agentcore-trailing-slash"],
)
@pytest.mark.parametrize("subpath", _ACCEPTED_HTTP_JSON_PATHS)
def test_build_http_json_target_url_accepts_valid_paths(base_url: str, subpath: str) -> None:
    expected = base_url.rstrip("/") + "/" + subpath
    result = build_http_json_target_url(base_url, subpath)
    assert result == expected


@pytest.mark.parametrize("base_url", [_FOUNDRY_BASE_URL, _AGENTCORE_BASE_URL], ids=["foundry", "agentcore"])
@pytest.mark.parametrize("subpath", _REJECTED_HTTP_JSON_PATHS)
def test_build_http_json_target_url_rejects_invalid_paths(base_url: str, subpath: str) -> None:
    with pytest.raises(A2AProxyPathError):
        build_http_json_target_url(base_url, subpath)


@pytest.mark.parametrize(
    "base_url",
    [
        "https://agent.example.com/a2a?x=1",
        "https://agent.example.com/a2a#frag",
    ],
    ids=["query-string", "fragment"],
)
def test_build_http_json_target_url_rejects_base_with_query_or_fragment(base_url: str) -> None:
    with pytest.raises(A2AProxyPathError):
        build_http_json_target_url(base_url, "v1/card")


def test_build_http_json_target_url_combinatorial_invariant() -> None:
    bases = [
        (_FOUNDRY_BASE_URL, a2a_http.URL(_FOUNDRY_BASE_URL).raw_path.rstrip(b"/") + b"/"),
        (_AGENTCORE_BASE_URL, a2a_http.URL(_AGENTCORE_BASE_URL).raw_path.rstrip(b"/") + b"/"),
    ]

    for length in range(1, 5):
        for seq in itertools.product(_COMBINATORIAL_TOKENS, repeat=length):
            subpath = "/".join(seq)
            must_reject = any(
                token in {".", ".."} or any(ch in token for ch in ("%", ";", "\\", "\x00")) for token in seq
            )
            for base_url, expected_prefix in bases:
                if must_reject:
                    with pytest.raises(A2AProxyPathError):
                        build_http_json_target_url(base_url, subpath)
                    continue

                try:
                    result = build_http_json_target_url(base_url, subpath)
                except A2AProxyPathError:
                    continue

                assert a2a_http.URL(result).raw_path.startswith(expected_prefix)

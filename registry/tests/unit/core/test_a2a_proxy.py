from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from registry.core.a2a_proxy import A2AProxyClientRegistry
from registry_pkgs.core.a2a_http import AsyncClient, MockTransport, Request, Response
from registry_pkgs.core.config import JwtSigningConfig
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


async def _close_registry(registry: A2AProxyClientRegistry) -> None:
    await registry.close()


async def test_agentcore_auth_checks_each_target_and_only_signs_on_demand():
    registry = A2AProxyClientRegistry(jwt_signing_config=_jwt_signing_config(), jwt_subject="jarvis-registry")
    other_url = "https://other.example.com/runtime"
    send = MagicMock(return_value=Response(200))
    try:
        with patch("registry.core.a2a_proxy.mint_agentcore_runtime_jwt", return_value="runtime-token") as sign:
            auth = registry.get("agent-one", agentcore_jwt=True).auth
            async with AsyncClient(auth=auth, transport=MockTransport(send)) as client:
                with pytest.raises(AgentCoreHostNotAllowedError, match="other.example.com"):
                    await client.get(other_url)
                sign.assert_not_called()
                send.assert_not_called()

                await client.get(_RUNTIME_URL)
                await client.get(_RUNTIME_URL)
                with pytest.raises(AgentCoreHostNotAllowedError):
                    await client.get(other_url)
                sign.assert_called_once()
                assert send.call_count == 2
                assert send.call_args.args[0].headers["Authorization"] == "Bearer runtime-token"
    finally:
        await registry.close()


async def test_agentcore_redirect_keeps_authorization_on_provider_origin():
    registry = A2AProxyClientRegistry(jwt_signing_config=_jwt_signing_config(), jwt_subject="jarvis-registry")
    other_url = "https://other.example.com/runtime"
    path = []

    def respond(request):
        path.append((str(request.url), "Authorization" in request.headers))
        return Response(307, headers={"Location": other_url}) if len(path) == 1 else Response(200)

    try:
        cached = registry.get("agent-one", agentcore_jwt=True)
        async with AsyncClient(
            auth=cached.auth, follow_redirects=cached.follow_redirects, transport=MockTransport(respond)
        ) as client:
            await client.get(_RUNTIME_URL)
        assert path == [(_RUNTIME_URL, True), (other_url, False)]
    finally:
        await registry.close()


async def test_get_with_unchanged_config_reuses_cached_client_and_auth():
    registry = A2AProxyClientRegistry(
        jwt_signing_config=_jwt_signing_config(),
        jwt_subject="jarvis-registry",
        jwt_expires_in_seconds=300,
    )
    runtime_jwt_config = _runtime_jwt_config()

    try:
        client = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=runtime_jwt_config)
        auth = client.auth

        same_client = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=runtime_jwt_config)

        assert same_client is client
        assert same_client.auth is auth
    finally:
        await _close_registry(registry)


async def test_get_with_changed_runtime_jwt_config_swaps_auth_on_same_client():
    registry = A2AProxyClientRegistry(
        jwt_signing_config=_jwt_signing_config(),
        jwt_subject="jarvis-registry",
        jwt_expires_in_seconds=300,
    )
    first_config = _runtime_jwt_config(issuer_host="issuer-one.example.com", audience="audience-one")
    second_config = _runtime_jwt_config(issuer_host="issuer-two.example.com", audience="audience-two")

    try:
        client = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=first_config)
        first_auth = client.auth
        first_claims = _signed_claims(client)

        same_client = registry.get("agent-one", agentcore_jwt=True, runtime_jwt_config=second_config)
        second_claims = _signed_claims(same_client)

        assert same_client is client
        assert same_client.auth is not first_auth
        assert first_claims["iss"] == "https://issuer-one.example.com"
        assert first_claims["aud"] == "audience-one"
        assert second_claims["iss"] == "https://issuer-two.example.com"
        assert second_claims["aud"] == "audience-two"
    finally:
        await _close_registry(registry)


async def test_get_for_non_agentcore_agent_has_no_auth_and_reuses_client():
    registry = A2AProxyClientRegistry(
        jwt_signing_config=_jwt_signing_config(),
        jwt_subject="jarvis-registry",
        jwt_expires_in_seconds=300,
    )

    try:
        client = registry.get("agent-one", agentcore_jwt=False)
        same_client = registry.get("agent-one", agentcore_jwt=False)

        assert same_client is client
        assert client.auth is None
    finally:
        await _close_registry(registry)

"""
Manual end-to-end test of the OAuth 2.0 Device Authorization Grant flow.

Verifies that:
1. Newly registered DCR clients do not receive the device_code grant and are rejected
   with ``unauthorized_client`` by ``POST /oauth2/device/code``.
2. The Jarvis Registry CLI (``jarvis-registry-cli``) completes the full root device flow
   against ``auth-server``: device authorization, browser IdP login + consent, token
   polling, JWT verification, and refresh token rotation.

Usage:
    NO_PROXY='*' uv run python scripts/test_device_flow.py
"""

from __future__ import annotations

import json
import os
import time
import webbrowser
from pathlib import Path

import httpx2
from dotenv import load_dotenv

# Use your own `.env` path or `.env.no-db`.
load_dotenv(Path(__file__).resolve().parents[1] / ".env.no-db")

from registry_pkgs.core.client_categories import REGISTRY_CLI_CLIENT_ID  # noqa: E402
from registry_pkgs.core.downstream_oauth import DEVICE_CODE_GRANT_TYPE  # noqa: E402
from registry_pkgs.core.jwt_utils import (  # noqa: E402
    DecodeError,
    InvalidTokenError,
    decode_jwt_with_jwk,
    find_matching_jwk,
    get_token_kid,
)

# ==================== Configuration ====================
AUTH_SERVER_EXTERNAL_URL = os.environ.get("AUTH_SERVER_EXTERNAL_URL", "http://localhost:8888")
JWT_AUDIENCE_MANAGED_AGENTS = os.environ.get("JWT_AUDIENCE_MANAGED_AGENTS", "jarvis-managed-agents")

DCR_REDIRECT_URI = "https://example.com/callback"
REQUEST_TIMEOUT_SECONDS = 10
SLOW_DOWN_BACKOFF_SECONDS = 5  # RFC 8628 §3.5


def _print_header(title: str) -> None:
    print(f"\n{'=' * 80}\n{title}\n{'=' * 80}")


def _print_json(label: str, data: dict) -> None:
    print(f"{label}:\n{json.dumps(data, indent=2, default=str)}")


def fetch_as_metadata(client: httpx2.Client) -> dict:
    _print_header("Authorization Server Metadata")
    response = client.get(f"{AUTH_SERVER_EXTERNAL_URL}/.well-known/oauth-authorization-server")
    response.raise_for_status()
    metadata = response.json()
    print(f"token_endpoint:                {metadata['token_endpoint']}")
    print(f"device_authorization_endpoint: {metadata['device_authorization_endpoint']}")
    print(f"registration_endpoint:         {metadata['registration_endpoint']}")
    print(f"jwks_uri:                      {metadata['jwks_uri']}")
    return metadata


def verify_dcr_client_cannot_use_device_flow(client: httpx2.Client, metadata: dict) -> None:
    _print_header("Negative Check — DCR client must not receive or use device_code grant")
    reg_response = client.post(
        metadata["registration_endpoint"],
        json={
            "client_name": "test-dcr-device-rejected",
            "redirect_uris": [DCR_REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token", DEVICE_CODE_GRANT_TYPE],
            "token_endpoint_auth_method": "none",
        },
    )
    reg_response.raise_for_status()
    dcr_client = reg_response.json()
    if DEVICE_CODE_GRANT_TYPE in dcr_client.get("grant_types", []):
        raise RuntimeError(f"DCR unexpectedly granted device_code: {dcr_client['grant_types']}")

    device_response = client.post(
        metadata["device_authorization_endpoint"],
        data={"client_id": dcr_client["client_id"]},
    )
    body = device_response.json()
    _print_json(f"[negative check] HTTP {device_response.status_code}", body)
    if device_response.status_code != 400 or body.get("error") != "unauthorized_client":
        raise RuntimeError(
            f"expected 400 unauthorized_client for DCR device request, got {device_response.status_code} {body}"
        )
    print("OK: DCR registration excluded device_code and /oauth2/device/code returned unauthorized_client.")


def start_device_flow(client: httpx2.Client, device_authorization_endpoint: str, *, client_id: str) -> dict:
    _print_header("Device Authorization Request")
    response = client.post(device_authorization_endpoint, data={"client_id": client_id, "scope": "skills-read"})
    response.raise_for_status()
    data = response.json()
    _print_json("Response body", data)
    print(f"\nuser_code: {data['user_code']}")
    print(f"Opening {data['verification_uri']} in your default browser...")
    webbrowser.open(data["verification_uri"])
    return data


def poll_for_token(
    client: httpx2.Client,
    token_endpoint: str,
    *,
    device_code: str,
    client_id: str,
    interval_seconds: int,
    expires_in_seconds: int,
) -> dict:
    _print_header("Polling Token Endpoint")
    deadline = time.monotonic() + expires_in_seconds
    while True:
        time.sleep(interval_seconds)
        payload = {"grant_type": DEVICE_CODE_GRANT_TYPE, "device_code": device_code, "client_id": client_id}

        response = client.post(token_endpoint, data=payload)
        body = response.json()
        _print_json(f"[poll] HTTP {response.status_code}", body)

        if response.status_code == 200:
            return body

        error = body.get("error")
        if error == "authorization_pending":
            if time.monotonic() > deadline:
                raise TimeoutError("device_code expired while waiting for user approval")
            continue
        if error == "slow_down":
            interval_seconds += SLOW_DOWN_BACKOFF_SECONDS
            continue

        raise RuntimeError(f"device flow failed: error={error} description={body.get('error_description')}")


def refresh_cli_token(client: httpx2.Client, token_endpoint: str, *, refresh_token: str) -> dict:
    _print_header("Refresh Token Rotation")
    response = client.post(
        token_endpoint,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": REGISTRY_CLI_CLIENT_ID,
        },
    )
    response.raise_for_status()
    body = response.json()
    _print_json("Refreshed token response", body)
    return body


def decode_and_print_tokens(token_response: dict, jwks: dict, issuer: str) -> None:
    _print_header("Decoded Tokens")

    access_token = token_response["access_token"]
    access_jwk = find_matching_jwk(jwks, get_token_kid(access_token))
    access_claims = decode_jwt_with_jwk(
        access_token,
        access_jwk,
        algorithms=["RS256"],
        issuer=issuer,
        audience=JWT_AUDIENCE_MANAGED_AGENTS,
    )
    _print_json("access_token claims", access_claims)

    refresh_token = token_response.get("refresh_token")
    if not refresh_token:
        return

    try:
        refresh_jwk = find_matching_jwk(jwks, get_token_kid(refresh_token))
        refresh_claims = decode_jwt_with_jwk(
            refresh_token,
            refresh_jwk,
            algorithms=["RS256"],
            issuer=issuer,
            audience=JWT_AUDIENCE_MANAGED_AGENTS,
        )
        _print_json("refresh_token claims", refresh_claims)
    except (DecodeError, InvalidTokenError):
        print(f"refresh_token (opaque, not a JWT): {refresh_token}")


def run_cli_device_flow(client: httpx2.Client, metadata: dict, jwks: dict) -> None:
    _print_header(f"Device Flow — {REGISTRY_CLI_CLIENT_ID}")
    device_data = start_device_flow(client, metadata["device_authorization_endpoint"], client_id=REGISTRY_CLI_CLIENT_ID)
    token_response = poll_for_token(
        client,
        metadata["token_endpoint"],
        device_code=device_data["device_code"],
        client_id=REGISTRY_CLI_CLIENT_ID,
        interval_seconds=device_data["interval"],
        expires_in_seconds=device_data["expires_in"],
    )
    _print_json("Token response", token_response)
    decode_and_print_tokens(token_response, jwks, metadata["issuer"])

    if token_response.get("refresh_token"):
        refreshed = refresh_cli_token(client, metadata["token_endpoint"], refresh_token=token_response["refresh_token"])
        decode_and_print_tokens(refreshed, jwks, metadata["issuer"])


def main() -> None:
    with httpx2.Client(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        metadata = fetch_as_metadata(client)
        jwks = client.get(metadata["jwks_uri"]).json()

        verify_dcr_client_cannot_use_device_flow(client, metadata)
        run_cli_device_flow(client, metadata, jwks)


if __name__ == "__main__":
    main()

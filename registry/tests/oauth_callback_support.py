"""Inputs shared by the MCP and GitHub OAuth callback tests."""

import hashlib

from httpx2 import AsyncClient

from registry.constants import MAX_RETURN_PATH_LENGTH
from registry.core.config import settings
from registry_pkgs.core.jwt_tokens import mint_crud_session_token


def full_length_callback(path: str) -> str:
    code = hashlib.shake_256(b"test-code").hexdigest(MAX_RETURN_PATH_LENGTH // 2)
    return f"{path}?state=callback-state&code=example%2Bcode{code}"[:MAX_RETURN_PATH_LENGTH]


def sign_in(client: AsyncClient, user_id: str, scope: str) -> None:
    token = mint_crud_session_token(
        settings.jwt_token_config,
        subject=user_id,
        token_type="access_token",
        expires_in_seconds=300,
        extra_claims={"scope": scope},
    )
    client.cookies.set(settings.session_cookie_name, token)

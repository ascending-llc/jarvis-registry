"""Redis-backed cache of MCP client ``initialize`` params, plus the ASGI capture middleware.

In stateless mode the gateway no longer keeps ``ctx.session.client_params`` in process, but URL-mode
elicitation support and deep-link client branding still need it on every request, possibly served by a
different pod. We cache the client's ``initialize`` params in Redis, keyed per (user, client) — with a
``jti`` discriminator for shared client ids — and read them back through :func:`get_client_params`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

from bson import ObjectId
from mcp.types import InitializeRequestParams
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from registry_pkgs.core.client_categories import ClientCategory, resolve_client_category
from registry_pkgs.core.config import JwtTokenConfig
from registry_pkgs.types import UserContextDict

from .asgi import read_http_body

logger = logging.getLogger(__name__)

# 30 days. Refreshed on every `initialize`, so an actively-used client's entry never expires out from
# under it; a client that stops connecting is reaped a month later.
_CLIENT_INFO_TTL_SECONDS = 2592000
_SCAN_COUNT = 1000

# Only these fields drive URL-elicitation support and branding; store nothing else from `initialize`.
# v2 models use snake_case field names, so `include` keys are snake_case; `by_alias=True` on dump keeps
# the stored JSON in the v1 camelCase shape, so v1-written entries still validate on load.
_PERSISTED_FIELDS = {"client_info", "capabilities", "protocol_version"}


def _client_key(prefix: str, user_id: str, client_id: str) -> str:
    return f"{prefix}:mcpgw:client:{user_id}:{client_id}"


def client_info_key(prefix: str, user_context: UserContextDict, jwt_config: JwtTokenConfig) -> str | None:
    """Build the Redis key for a user's client-info, or ``None`` when it must not be cached.

    - No key without a ``user_id`` or with an empty ``client_id`` (treated as unauthenticated, matching
      ``_extract_authenticated_user_context``).
    - DCR client ids map one-to-one to an app, so they key on ``{user_id}:{client_id}`` alone.
    - Shared client ids (``user-generated``, ``jarvis-headless-agent``, ``jarvis-registry-cli``,
      ``REGISTRY_APP``) are presented by several apps, so they additionally key on the token's ``jti``.
      Without a ``jti`` there is no safe key — caching under a shared id alone would let one app's
      capabilities (e.g. URL-elicitation support) leak onto another.
    """
    user_id = user_context.get("user_id")
    client_id = user_context.get("client_id")
    if not user_id or not client_id:
        return None

    base_key = _client_key(prefix, user_id, client_id)
    if resolve_client_category(client_id, jwt_config) is ClientCategory.MCP_DCR:
        return base_key

    jti = user_context.get("jti")
    if not jti:
        return None
    return f"{base_key}:{jti}"


class ClientInfoStore:
    """Single-round-trip SET/GET of :class:`InitializeRequestParams`, keyed by :func:`client_info_key`."""

    def __init__(self, redis_client: Redis, key_prefix: str, jwt_config: JwtTokenConfig) -> None:
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._jwt_config = jwt_config

    def key_for(self, user_context: UserContextDict) -> str | None:
        return client_info_key(self._key_prefix, user_context, self._jwt_config)

    async def save(self, key: str, params: InitializeRequestParams) -> None:
        await self._redis.set(
            key,
            params.model_dump_json(include=_PERSISTED_FIELDS, by_alias=True),
            ex=_CLIENT_INFO_TTL_SECONDS,
        )

    async def load(self, key: str) -> InitializeRequestParams | None:
        """Return the cached params, or ``None`` on a miss, a parse error, or a Redis error.

        A Redis error is treated as a miss so the caller degrades to the plain-text URL and
        ``UNRECOGNIZED`` branding instead of failing the tool call.
        """
        try:
            raw = await self._redis.get(key)
        except RedisError:
            logger.warning("Failed to read cached client-info at key %s; treating as a miss.", key, exc_info=True)
            return None
        return self._parse(key, raw)

    async def load_many_for_dcr(self, user_id: str, client_ids: list[str]) -> dict[str, InitializeRequestParams | None]:
        """Read the user's MCP DCR cache entries in one round trip."""
        if not client_ids:
            return {}
        keys = [_client_key(self._key_prefix, user_id, client_id) for client_id in client_ids]
        values = await self._redis.mget(keys)
        return {client_id: self._parse(key, raw) for client_id, key, raw in zip(client_ids, keys, values, strict=True)}

    async def delete_for_clients(self, user_id: str, client_ids: set[str]) -> int:
        """Remove matching clients' cache entries across all of the user's token IDs."""
        if not ObjectId.is_valid(user_id):
            raise ValueError("Invalid user ID")
        if not client_ids:
            return 0
        prefix = _client_key(self._key_prefix, user_id, "")
        async with self._redis.pipeline(transaction=False) as pipe:
            async for key in self._redis.scan_iter(match=f"{prefix}*", count=_SCAN_COUNT):
                client_id = key.removeprefix(prefix).partition(":")[0]
                if client_id in client_ids:
                    pipe.delete(key)
            return sum(await pipe.execute())

    async def delete_all_for_user(self, user_id: str) -> int:
        """Remove every cached client-info entry for ``user_id`` across all clients and token IDs."""
        if not ObjectId.is_valid(user_id):
            raise ValueError("Invalid user ID")
        prefix = _client_key(self._key_prefix, user_id, "")
        async with self._redis.pipeline(transaction=False) as pipe:
            async for key in self._redis.scan_iter(match=f"{prefix}*", count=_SCAN_COUNT):
                pipe.delete(key)
            return sum(await pipe.execute())

    @staticmethod
    def _parse(key: str, raw: str | bytes | None) -> InitializeRequestParams | None:
        if raw is None:
            return None
        try:
            return InitializeRequestParams.model_validate_json(raw)
        except ValueError:
            logger.warning("Failed to parse cached client-info at key %s; ignoring.", key)
            return None


class ClientInfoCaptureMiddleware:
    """ASGI wrapper that captures ``initialize`` params into :class:`ClientInfoStore`.

    FastMCP exposes no handler hook for ``initialize`` and builds ``ServerSession`` internally, so the
    only place to capture client info is at the ASGI boundary. For a POST we buffer the body, and if it
    is a JSON-RPC ``initialize`` we persist its params before replaying the body to the inner app.

    Cache failures never block the request: parse and Redis errors are logged and the request proceeds.
    The store is resolved per request via ``store_provider`` because the container is built lazily,
    after the app (and this middleware) is mounted.
    """

    def __init__(self, app: ASGIApp, store_provider: Callable[[], ClientInfoStore | None]) -> None:
        self._app = app
        self._store_provider = store_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self._app(scope, receive, send)
            return

        body = await read_http_body(receive)
        if body is None:
            return

        try:
            await self._maybe_capture(scope, body)
        except Exception:
            logger.warning("Failed to capture client-info from initialize request; proceeding.", exc_info=True)

        await self._app(scope, _replay(body, receive), send)

    async def _maybe_capture(self, scope: Scope, body: bytes) -> None:
        # Cheap pre-filter: only `initialize` bodies matter, so skip the JSON parse for the far more
        # frequent tool-call POSTs on the hot path. A rare false positive just falls through to parse.
        if b'"initialize"' not in body:
            return

        data = json.loads(body)
        # Batched JSON-RPC arrays are not handled; the gateway doesn't support batching.
        if not isinstance(data, dict) or data.get("method") != "initialize":
            return

        store = self._store_provider()
        if store is None:
            return

        # Key off scope state directly. The read side (get_client_params) additionally requires a
        # valid ObjectId user_id, so a malformed-but-truthy id may be written here yet never read —
        # a harmless orphan key reaped by TTL. This asymmetry is intentional, not a latent bug.
        user_context: UserContextDict | None = scope.get("state", {}).get("user")
        if user_context is None:
            return

        key = store.key_for(user_context)
        if key is None:
            return

        params = InitializeRequestParams.model_validate(data.get("params") or {})
        try:
            await store.save(key, params)
        except RedisError:
            logger.warning("Failed to persist client-info to Redis; proceeding.", exc_info=True)


def _replay(body: bytes, original_receive: Receive) -> Receive:
    """Yield the buffered body once, then delegate every later call to the original ``receive``.

    Delegating — rather than returning a synthetic ``http.disconnect`` — is essential on the SSE path:
    the streaming response runs a disconnect monitor that polls ``receive()`` and cancels the whole
    response (including in-flight progress notifications) the instant it sees ``http.disconnect``. A
    synthetic disconnect would fire immediately and tear down slow/streaming tool calls. The real
    ``receive`` instead blocks until a genuine client disconnect, preserving streaming semantics.
    """
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await original_receive()

    return receive

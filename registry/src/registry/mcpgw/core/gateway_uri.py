"""Route a returned resource link through exactly one gateway."""

import re
from urllib.parse import quote, unquote

from mcp.types import ContentBlock, ResourceLink

_SCHEME = "jarvis"
_AUTHORITY = "server"
_RESOURCE = "resource"
_QUERY_KEY = "uri"
_PREFIX = f"{_SCHEME}://{_AUTHORITY}/"
_GATEWAY_URI = re.compile(rf"{_PREFIX}([0-9a-f]{{24}})/{_RESOURCE}\?{_QUERY_KEY}=([^&#\s]+)")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


def build_gateway_resource_uri(server_id: str, downstream_uri: str) -> str:
    return f"{_PREFIX}{server_id}/{_RESOURCE}?{_QUERY_KEY}={quote(downstream_uri, safe='')}"


def parse_gateway_resource_uri(uri: str) -> tuple[str, str] | None:
    match = _GATEWAY_URI.fullmatch(uri)
    if match is None or _BAD_ESCAPE.search(match[2]):
        return None
    try:
        return match[1], unquote(match[2], errors="strict")
    except UnicodeDecodeError:
        return None


def rewrite_resource_links(blocks: list[ContentBlock], server_id: str) -> list[ContentBlock]:
    return [
        block.model_copy(update={"uri": build_gateway_resource_uri(server_id, block.uri)})
        if isinstance(block, ResourceLink)
        else block
        for block in blocks
    ]

import pytest
from mcp.types import EmbeddedResource, ResourceLink, TextContent, TextResourceContents

from registry.mcpgw.core.gateway_uri import (
    build_gateway_resource_uri,
    parse_gateway_resource_uri,
    rewrite_resource_links,
)

SERVER = "abcdef01" * 3
PREFIX = f"jarvis://server/{SERVER}/resource?uri="


@pytest.mark.parametrize("inner", ["demo://file/0002?x=1#y", "demo://中文/a b+%20%ZZ", PREFIX + "demo%3A%2F%2Fa"])
def test_gateway_uri_round_trip(inner: str) -> None:
    assert parse_gateway_resource_uri(build_gateway_resource_uri(SERVER, inner)) == (SERVER, inner)


def test_encoding_and_literal_plus() -> None:
    assert (
        build_gateway_resource_uri(SERVER, "demo://file/0002?x=1#y") == PREFIX + "demo%3A%2F%2Ffile%2F0002%3Fx%3D1%23y"
    )
    assert parse_gateway_resource_uri(PREFIX + "a+b") == (SERVER, "a+b")


@pytest.mark.parametrize(
    "uri",
    [
        PREFIX.replace("jarvis:", "other:") + "a",
        PREFIX.replace("//server", "//other") + "a",
        PREFIX.replace(SERVER, SERVER[:-1]) + "a",
        PREFIX.replace(SERVER, SERVER.upper()) + "a",
        PREFIX.replace(SERVER, "z" * 24) + "a",
        PREFIX.replace("/resource", "/extra/resource") + "a",
        PREFIX.split("?")[0],
        PREFIX,
        PREFIX + "a#",
        PREFIX + "a#fragment",
        PREFIX + "a&uri=b",
        PREFIX + "a&x=b",
        PREFIX + "%ZZ",
        PREFIX + "%2",
        PREFIX + "%ff",
        PREFIX + "a b",
        PREFIX + "a\n",
    ],
)
def test_invalid_gateway_uri(uri: str) -> None:
    assert parse_gateway_resource_uri(uri) is None


def test_rewrite_preserves_metadata_and_other_blocks() -> None:
    link = ResourceLink(
        type="resource_link",
        name="file",
        uri="demo://a",
        title="Title",
        description="doc",
        size=10,
        mime_type="text/plain",
        annotations={"priority": 0.7},
        _meta={"key": "value"},
    )
    text = TextContent(type="text", text="note")
    embedded = EmbeddedResource(type="resource", resource=TextResourceContents(uri="demo://a", text="data"))
    blocks = [link, text, embedded, link]
    result = rewrite_resource_links(blocks, SERVER)
    assert result == [link.model_copy(update={"uri": PREFIX + "demo%3A%2F%2Fa"}), text, embedded, result[0]]
    assert result[1] is text and result[2] is embedded
    assert link.uri == "demo://a"

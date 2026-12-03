"""SEP-2640 (``io.modelcontextprotocol/skills``) extension handlers for mcpgw.

Exposes downstream servers' full, untruncated ``serverInstructions`` as on-demand Agent Skills
over standard MCP ``skills/list``, ``skills/get``, and ``resources/read`` (``skill://`` URIs)
with exact UTF-8 byte sizes and SHA-256 digests.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

import yaml
from mcp.server.lowlevel.server import ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    PaginatedRequestParams,
    ReadResourceResult,
    TextResourceContents,
)
from pydantic import BaseModel

from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer

from .core.types import McpAppContext

SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILL_URI_PREFIX = "skill://"
BUILTIN_GATEWAY_SKILL_NAME = "jarvis-gateway-guide"
BUILTIN_GATEWAY_SKILL_URI = f"{SKILL_URI_PREFIX}{BUILTIN_GATEWAY_SKILL_NAME}/SKILL.md"
_MAX_NATIVE_SKILLS = 100
_MAX_SKILL_NAME_CHARS = 64
_MAX_DESCRIPTION_CHARS = 200
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")


class SkillResourceManifest(BaseModel):
    """Single file manifest entry inside a SEP-2640 skill."""

    uri: str
    digest: str
    size: int


class SkillEntry(BaseModel):
    """SEP-2640 skill catalog entry."""

    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResourceManifest]


class ListSkillsResult(BaseModel):
    """Response payload for ``skills/list``."""

    skills: list[SkillEntry]


class GetSkillRequestParams(BaseModel):
    """Request parameters for ``skills/get``."""

    uri: str


class GetSkillResult(BaseModel):
    """Response payload for ``skills/get``."""

    skill: SkillEntry


@dataclass(frozen=True, slots=True)
class _SynthesizedSkill:
    entry: SkillEntry
    content: str


def _slugify_skill_name(server_path: str, server_id: str, seen: set[str]) -> str:
    """Build a valid Agent Skills identifier (``[a-z0-9-]``, <= 64 chars) ending in ``-guide``."""
    raw = server_path.strip("/").replace("/", "-").lower()
    slug = _MULTI_HYPHEN_RE.sub("-", _SLUG_INVALID_RE.sub("-", raw)).strip("-") or "server"
    suffix = "-guide"
    base = f"{slug[: _MAX_SKILL_NAME_CHARS - len(suffix)].rstrip('-')}{suffix}"
    if base not in seen:
        seen.add(base)
        return base

    disambiguator = f"-{server_id[-6:].lower()}{suffix}"
    candidate = f"{slug[: _MAX_SKILL_NAME_CHARS - len(disambiguator)].rstrip('-')}{disambiguator}"
    seen.add(candidate)
    return candidate


def _build_skill_description(server_name: str, instructions: str) -> str:
    """Build a concise single-line description from the server name and first line of instructions."""
    first_line = next((line.strip() for line in instructions.splitlines() if line.strip()), "")
    prefix = f"Usage guide for {server_name} MCP server"
    if not first_line:
        return prefix
    combined = f"{prefix}: {first_line}"
    if len(combined) <= _MAX_DESCRIPTION_CHARS:
        return combined
    return combined[: _MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."


def synthesize_server_instructions_skill(
    server: ExtendedMCPServer,
    seen_names: set[str],
) -> _SynthesizedSkill | None:
    """Synthesize a SEP-2640 skill from a server's full ``serverInstructions``, or None if absent."""
    config = server.config if isinstance(server.config, dict) else {}
    raw_instructions = config.get("serverInstructions")
    if not isinstance(raw_instructions, str):
        return None
    instructions = raw_instructions.strip()
    if not instructions:
        return None

    server_id = str(server.id)
    skill_name = _slugify_skill_name(server.path, server_id, seen_names)
    uri = f"{SKILL_URI_PREFIX}{skill_name}/SKILL.md"
    frontmatter: dict[str, Any] = {
        "name": skill_name,
        "description": _build_skill_description(server.serverName, instructions),
        "metadata": {
            "server_id": server_id,
            "server_name": server.serverName,
            "server_path": server.path,
            "source": "server_instructions",
        },
    }
    rendered_frontmatter = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    content = f"---\n{rendered_frontmatter}\n---\n\n# {server.serverName} Usage Guide\n\n{instructions}\n"
    raw_bytes = content.encode("utf-8")
    digest = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"

    entry = SkillEntry(
        uri=uri,
        frontmatter=frontmatter,
        resources=[SkillResourceManifest(uri=uri, digest=digest, size=len(raw_bytes))],
    )
    return _SynthesizedSkill(entry=entry, content=content)


def build_builtin_gateway_skill() -> _SynthesizedSkill:
    """Build the always-available built-in Jarvis Registry gateway usage skill (SEP-2640)."""
    frontmatter: dict[str, Any] = {
        "name": BUILTIN_GATEWAY_SKILL_NAME,
        "description": (
            "Usage guide for Jarvis Registry MCP gateway (discover_servers, native resources/prompts, "
            "and optional global direct-connect upgrade)."
        ),
        "metadata": {
            "source": "jarvis_gateway_builtin",
            "version": "1.0.0",
        },
    }
    body = (
        "# Jarvis Registry MCP Gateway Usage Guide\n\n"
        "Use Jarvis Registry (`mcpgw`) as the single stateless entry point for enterprise MCP servers and A2A agents.\n\n"
        "## Standard Workflow\n"
        "1. Call `discover_servers` with concise keywords (default `top_n=3`) before claiming an external capability is unavailable.\n"
        "2. For one-off or simple read-only calls, execute directly through `mcpgw` (`execute_tool`, `read_resource`, `get_prompt`).\n"
        "3. Native MCP `resources/list`, `resources/templates/list`, `resources/read`, `prompts/list`, and `prompts/get` are served directly by `mcpgw` with full ACL, consent, and OAuth enforcement.\n"
        "4. When a browser consent or OAuth URL is returned, show the URL verbatim to the user and retry once authorization completes.\n"
        "5. For multi-step/frequent downstream servers or when native tool annotations and fine-grained approvals are required, call `get_direct_connect_guide` to register a `jarvis-<server_name>` entry in the client's global MCP configuration.\n"
    )
    rendered_frontmatter = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    content = f"---\n{rendered_frontmatter}\n---\n\n{body}"
    raw_bytes = content.encode("utf-8")
    digest = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
    entry = SkillEntry(
        uri=BUILTIN_GATEWAY_SKILL_URI,
        frontmatter=frontmatter,
        resources=[SkillResourceManifest(uri=BUILTIN_GATEWAY_SKILL_URI, digest=digest, size=len(raw_bytes))],
    )
    return _SynthesizedSkill(entry=entry, content=content)


def build_accessible_skills(servers: list[ExtendedMCPServer]) -> dict[str, _SynthesizedSkill]:
    """Build URI-indexed skills (built-in gateway guide + accessible server guides), bounded by ``_MAX_NATIVE_SKILLS``."""
    builtin = build_builtin_gateway_skill()
    skills_by_uri: dict[str, _SynthesizedSkill] = {builtin.entry.uri: builtin}
    seen_names: set[str] = {BUILTIN_GATEWAY_SKILL_NAME}
    for server in servers:
        if len(skills_by_uri) >= _MAX_NATIVE_SKILLS:
            break
        synthesized = synthesize_server_instructions_skill(server, seen_names)
        if synthesized is not None:
            skills_by_uri[synthesized.entry.uri] = synthesized
    return skills_by_uri


async def read_gateway_skill_resource(
    servers: list[ExtendedMCPServer],
    uri: str,
) -> ReadResourceResult:
    """Serve exact bytes of an accessible synthesized ``skill://`` resource for ``resources/read``."""
    skills = build_accessible_skills(servers)
    skill = skills.get(uri)
    if skill is None:
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown or unauthorized skill URI: {uri}")
    return ReadResourceResult(
        contents=[
            TextResourceContents(
                uri=uri,
                mimeType="text/markdown",
                text=skill.content,
            )
        ]
    )


def register_skills_extension_handlers(
    mcp: MCPServer[McpAppContext],
    *,
    load_accessible_servers,
) -> None:
    """Advertise ``io.modelcontextprotocol/skills`` and bind ``skills/list`` and ``skills/get``."""

    async def handle_list_skills(
        ctx: ServerRequestContext[McpAppContext],
        _params: PaginatedRequestParams | None,
    ) -> ListSkillsResult:
        servers = await load_accessible_servers(ctx)
        skills = build_accessible_skills(servers)
        return ListSkillsResult(skills=[item.entry for item in skills.values()])

    async def handle_get_skill(
        ctx: ServerRequestContext[McpAppContext],
        params: GetSkillRequestParams,
    ) -> GetSkillResult:
        uri = params.uri.strip()
        if not uri.startswith(SKILL_URI_PREFIX):
            raise MCPError(code=INVALID_PARAMS, message=f"Invalid skill URI: {uri}")
        servers = await load_accessible_servers(ctx)
        skills = build_accessible_skills(servers)
        skill = skills.get(uri)
        if skill is None:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown or unauthorized skill URI: {uri}")
        return GetSkillResult(skill=skill.entry)

    lowlevel = mcp._lowlevel_server
    lowlevel.extensions[SKILLS_EXTENSION_ID] = {}
    lowlevel.add_request_handler("skills/list", PaginatedRequestParams, handle_list_skills)
    lowlevel.add_request_handler("skills/get", GetSkillRequestParams, handle_get_skill)

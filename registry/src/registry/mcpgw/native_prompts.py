"""Per-user native MCP prompt naming and catalog lookup."""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from beanie import PydanticObjectId
from mcp import types
from mcp.server.mcpserver import Context
from pydantic import ValidationError

from registry_pkgs.models import ResourceType

from ..auth.dependencies import UserContextDict
from ..services.server_service import PromptCatalogServer
from .core.types import McpAppContext

logger = logging.getLogger(__name__)

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_SERVER_ID_SUFFIX_LEN = 6


@dataclass(frozen=True, slots=True)
class NativePromptEntry:
    """Resolved native prompt entry mapped to its downstream server and original prompt name."""

    server_id: str
    server_name: str
    prompt_name: str
    prompt: types.Prompt


@dataclass(frozen=True, slots=True)
class _PromptCandidate:
    server_id: str
    server_name: str
    index: int
    prompt_name: str
    description: str
    arguments: list[types.PromptArgument] | None
    base_name: str


def _clean_name(value: str) -> str:
    return _UNSAFE_NAME_CHARS.sub("_", value)


def _parse_prompt_arguments(
    raw_arguments: object,
    *,
    server_id: str,
    index: int,
) -> tuple[bool, list[types.PromptArgument] | None]:
    if raw_arguments is None:
        return True, None
    if not isinstance(raw_arguments, list):
        logger.warning(
            "Skipping malformed stored prompt: arguments is not a list (server_id=%s, index=%d)",
            server_id,
            index,
        )
        return False, None
    validated: list[types.PromptArgument] = []
    for raw_arg in raw_arguments:
        try:
            validated.append(types.PromptArgument.model_validate(raw_arg))
        except (ValidationError, TypeError):
            logger.warning(
                "Skipping malformed stored prompt: invalid argument definition (server_id=%s, index=%d)",
                server_id,
                index,
            )
            return False, None
    return True, validated


def build_prompt_name_map(servers: list[PromptCatalogServer]) -> dict[str, NativePromptEntry]:
    """Build a deterministic native prompt name -> entry map for a user's accessible servers."""
    candidates: list[_PromptCandidate] = []
    for server in sorted(servers, key=lambda item: item.server_id):
        cleaned_server = _clean_name(server.normalized_server_name)
        for index, raw_prompt in enumerate(server.prompts):
            if not isinstance(raw_prompt, Mapping):
                logger.warning(
                    "Skipping malformed stored prompt: entry is not a mapping (server_id=%s, index=%d)",
                    server.server_id,
                    index,
                )
                continue

            raw_name = raw_prompt.get("name")
            if not isinstance(raw_name, str) or not raw_name:
                logger.warning(
                    "Skipping malformed stored prompt: missing string name (server_id=%s, index=%d)",
                    server.server_id,
                    index,
                )
                continue

            ok, arguments = _parse_prompt_arguments(
                raw_prompt.get("arguments"),
                server_id=server.server_id,
                index=index,
            )
            if not ok:
                continue

            raw_description = raw_prompt.get("description")
            if isinstance(raw_description, str) and raw_description:
                description = f"[{server.server_name}] {raw_description}"
            else:
                description = f"[{server.server_name}]"

            candidates.append(
                _PromptCandidate(
                    server_id=server.server_id,
                    server_name=server.server_name,
                    index=index,
                    prompt_name=raw_name,
                    description=description,
                    arguments=arguments,
                    base_name=f"{cleaned_server}__{_clean_name(raw_name)}",
                )
            )

    base_counts = Counter(candidate.base_name for candidate in candidates)
    pass1_names = [
        f"{candidate.base_name}_{candidate.server_id[-_SERVER_ID_SUFFIX_LEN:]}"
        if base_counts[candidate.base_name] > 1
        else candidate.base_name
        for candidate in candidates
    ]

    pass1_counts = Counter(pass1_names)
    result: dict[str, NativePromptEntry] = {}
    for candidate, pass1_name in zip(candidates, pass1_names, strict=True):
        final_name = f"{pass1_name}_{candidate.index}" if pass1_counts[pass1_name] > 1 else pass1_name
        if final_name in result:
            logger.warning(
                "Duplicate native prompt name %r after collision resolution; keeping first entry (server_id=%s)",
                final_name,
                candidate.server_id,
            )
            continue
        prompt = types.Prompt(
            name=final_name,
            title=candidate.prompt_name,
            description=candidate.description,
            arguments=candidate.arguments,
        )
        result[final_name] = NativePromptEntry(
            server_id=candidate.server_id,
            server_name=candidate.server_name,
            prompt_name=candidate.prompt_name,
            prompt=prompt,
        )
    return result


async def load_prompt_name_map(
    context: Context[McpAppContext],
    user_context: UserContextDict,
) -> dict[str, NativePromptEntry]:
    """Load the calling user's accessible prompt catalog and build its lookup map."""
    lifespan = context.request_context.lifespan_context
    accessible_ids = await lifespan.acl_service.get_accessible_resource_ids(
        user_id=PydanticObjectId(user_context["user_id"]),
        resource_type=ResourceType.MCPSERVER.value,
    )
    servers = await lifespan.server_service.list_prompt_catalog(list(accessible_ids))
    return build_prompt_name_map(servers)

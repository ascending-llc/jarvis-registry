import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import yaml
from pydantic import ValidationError

from registry_pkgs.models.enums import SkillSyncSkillErrorCode, SkillSyncSkillErrorPhase
from registry_pkgs.models.skill_sync_job import SkillSyncDiscoverySummary, SkillSyncSkillError

from ..constants import MAX_SKILL_FILE_COUNT, MAX_SKILL_FILES_TOTAL_SIZE
from ..models.skill_frontmatter import (
    ClaudeCodeSkillFrontmatter,
    dump_claude_code_frontmatter,
    parse_claude_code_frontmatter,
)
from .skill_sync_github_service import ExtractedAuxFile, ExtractedSkillFolder, ExtractionResult

logger = logging.getLogger(__name__)


@dataclass
class DiscoveredSkill:
    upstream_id: str
    name: str
    description: str
    body: str
    frontmatter: dict[str, Any]
    user_invocable: bool
    disable_model_invocation: bool
    allowed_tools: list[str] | None
    files: list[ExtractedAuxFile] = field(default_factory=list)


@dataclass
class DiscoveryResult:
    skills: list[DiscoveredSkill]
    errors: list[SkillSyncSkillError]
    summary: SkillSyncDiscoverySummary


class SkillSyncDiscoveryService:
    """Convert safely extracted folders into validated Skill candidates and item errors.

    Discovery reads ``SKILL.md`` files, validates frontmatter and per-Skill limits, and
    returns valid candidates plus structured errors and summary data. It is deliberately
    side-effect free with respect to GitHub, jobs, sources, and synchronized Skill records.
    """

    def discover_skills(self, extraction: ExtractionResult) -> DiscoveryResult:
        """Validate each extracted SKILL.md independently and retain item-level errors.

        Returning valid skills and errors together lets the apply phase make partial progress
        while preserving previously synced entries for paths that failed this discovery run.
        """
        skills: list[DiscoveredSkill] = []
        errors: list[SkillSyncSkillError] = []
        skipped_paths: list[str] = list(extraction.skipped_paths)
        seen_names: dict[str, str] = {}

        for folder_path in extraction.oversized_skill_paths:
            errors.append(
                SkillSyncSkillError(
                    skillPath=folder_path,
                    upstreamId=folder_path,
                    errorCode=SkillSyncSkillErrorCode.FILE_TOO_LARGE,
                    errorMessage=f"Skill folder '{folder_path}' contains a file exceeding the size limit",
                    phase=SkillSyncSkillErrorPhase.EXTRACTION,
                )
            )

        for folder in extraction.skill_folders:
            skill_or_error = _process_skill_folder(folder, seen_names)
            if isinstance(skill_or_error, DiscoveredSkill):
                skills.append(skill_or_error)
            else:
                errors.append(skill_or_error)

        summary = SkillSyncDiscoverySummary(
            discoveredSkillCount=len(skills),
            discoveredFileCount=sum(1 + len(s.files) for s in skills),
            skippedPaths=skipped_paths,
        )
        return DiscoveryResult(skills=skills, errors=errors, summary=summary)


def _process_skill_folder(
    folder: ExtractedSkillFolder,
    seen_names: dict[str, str],
) -> DiscoveredSkill | SkillSyncSkillError:
    path = folder.root_relative_path

    try:
        raw = folder.skill_md_path.read_bytes()
    except Exception as exc:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.SKILL_PARSE_FAILED,
            errorMessage=f"Failed to read SKILL.md: {exc}",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    try:
        # utf-8-sig also drops a leading BOM, which Windows editors may add and which would hide the first fence.
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.SKILL_PARSE_FAILED,
            errorMessage="SKILL.md contains non-UTF-8 content",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    parsed = _parse_frontmatter(content)
    if parsed is None:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.SKILL_PARSE_FAILED,
            errorMessage="SKILL.md has no valid YAML frontmatter",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    raw_frontmatter, body = parsed
    try:
        frontmatter: ClaudeCodeSkillFrontmatter = parse_claude_code_frontmatter(raw_frontmatter)
    except ValidationError as exc:
        name_missing = any(error["loc"] == ("name",) for error in exc.errors())
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=(
                SkillSyncSkillErrorCode.SKILL_NAME_MISSING
                if name_missing
                else SkillSyncSkillErrorCode.SKILL_PARSE_FAILED
            ),
            errorMessage=f"SKILL.md frontmatter validation failed: {exc.errors(include_url=False, include_input=False)}",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    # The Agent Skills spec requires `name` to match the skill's parent directory name.
    folder_name = PurePosixPath(path).name
    if frontmatter.name != folder_name:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.SKILL_NAME_MISMATCH,
            errorMessage=f"Skill name '{frontmatter.name}' does not match its folder name '{folder_name}'",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    if frontmatter.name in seen_names:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.DUPLICATE_SKILL_NAME,
            errorMessage=f"Duplicate skill name '{frontmatter.name}', first seen at {seen_names[frontmatter.name]}",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    seen_names[frontmatter.name] = path

    if len(folder.aux_files) > MAX_SKILL_FILE_COUNT:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.TOO_MANY_FILES,
            errorMessage=f"Skill has {len(folder.aux_files)} auxiliary files, max {MAX_SKILL_FILE_COUNT}",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    # The same cap Registry's skill API applies, so a synced skill stays editable there.
    total_size = sum(aux_file.size for aux_file in folder.aux_files)
    if total_size > MAX_SKILL_FILES_TOTAL_SIZE:
        return SkillSyncSkillError(
            skillPath=path,
            upstreamId=path,
            errorCode=SkillSyncSkillErrorCode.SKILL_TOO_LARGE,
            errorMessage=f"Skill's auxiliary files total {total_size} bytes, max {MAX_SKILL_FILES_TOTAL_SIZE}",
            phase=SkillSyncSkillErrorPhase.DISCOVERY,
        )

    return DiscoveredSkill(
        upstream_id=path,
        name=frontmatter.name,
        description=frontmatter.description,
        body=body,
        frontmatter=dump_claude_code_frontmatter(frontmatter, exclude_unset=True),
        user_invocable=frontmatter.userInvocable,
        disable_model_invocation=frontmatter.disableModelInvocation,
        allowed_tools=frontmatter.allowedTools,
        files=folder.aux_files,
    )


def _index_closing_fence(text: str) -> int:
    """Return the newline index before the first standalone closing fence.

    A closing fence must be terminated by LF, CRLF, or the end of the string.
    A bare CR is not a valid line terminator.
    """
    for newline_index, character in enumerate(text):
        if character != "\n":
            continue

        fence_start = newline_index + 1
        fence_end = fence_start + 3
        if text[fence_start:fence_end] != "---":
            continue

        if fence_end == len(text) or text[fence_end] == "\n" or text.startswith("\r\n", fence_end):
            return newline_index

    return -1


def _parse_frontmatter(content: str) -> tuple[dict[str, Any], str] | None:
    stripped = content.lstrip()
    if not stripped.startswith("---"):
        return None
    after_first_fence = stripped[3:]
    if after_first_fence and after_first_fence[0] != "\n" and not after_first_fence.startswith("\r\n"):
        return None
    end_idx = _index_closing_fence(after_first_fence)
    if end_idx == -1:
        return None
    yaml_str = after_first_fence[:end_idx]
    body_start = end_idx + 4
    body = after_first_fence[body_start:].lstrip("\n\r")
    try:
        fm = yaml.safe_load(yaml_str)
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict):
        return None
    return fm, body

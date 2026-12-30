import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest

from registry.container import RegistryContainer
from registry.services.skill_sync_github_service import (
    GitHubDownloadError,
    SkillSyncGitHubService,
    _match_prefix,
    _strip_top_dir,
)
from registry_pkgs.core.egress import per_call_httpx2_client
from registry_pkgs.models.enums import SkillSyncJobErrorCode


def _make_tarball(
    files: dict[str, bytes],
    top_dir: str = "owner-repo-abc1234",
    modes: dict[str, int] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            full_path = f"{top_dir}/{name}"
            info = tarfile.TarInfo(name=full_path)
            info.size = len(content)
            if modes and name in modes:
                info.mode = modes[name]
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _service(*responses: httpx2.Response | httpx2.HTTPError) -> SkillSyncGitHubService:
    pool = httpx2.MockTransport(Mock(side_effect=responses))
    return SkillSyncGitHubService(lambda: per_call_httpx2_client(pool))


@pytest.mark.asyncio
async def test_resolve_commit_sha_success() -> None:
    sha = "a" * 40
    service = _service(httpx2.Response(200, json={"sha": sha}))
    assert await service.resolve_commit_sha(owner="org", repo="repo", ref="main", access_token="tok") == sha


@pytest.mark.parametrize(
    "status, error",
    [
        (401, SkillSyncJobErrorCode.GITHUB_AUTH_FAILED),
        (404, SkillSyncJobErrorCode.GITHUB_NOT_FOUND),
    ],
)
async def test_resolve_commit_sha_failure(status: int, error: SkillSyncJobErrorCode) -> None:
    service = _service(httpx2.Response(status))
    with pytest.raises(GitHubDownloadError) as exc_info:
        await service.resolve_commit_sha(owner="o", repo="r", ref="main", access_token="tok")
    assert exc_info.value.error_code == error


@pytest.mark.asyncio
async def test_download_tarball_isolates_commit_and_download_cookies_across_redirects(tmp_path: Path) -> None:
    tarball = _make_tarball({"skills/hello/SKILL.md": b"# Hello"})
    sha = "a" * 40
    commit_url = "https://api.github.com/repos/org/repo/commits/main"
    archive_url = f"https://api.github.com/repos/org/repo/tarball/{sha}"
    download_url = f"https://codeload.github.com/org/repo/tar.gz/{sha}"
    requests: list[httpx2.Request] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if str(request.url) == commit_url:
            return httpx2.Response(200, json={"sha": sha}, headers={"Set-Cookie": "commit=1; Path=/"})
        if str(request.url) == archive_url:
            return httpx2.Response(302, headers={"Location": download_url})
        assert str(request.url) == download_url
        return httpx2.Response(200, content=tarball, headers={"Set-Cookie": "archive=1; Path=/"})

    container = RegistryContainer(Mock(), db_client=Mock(), redis_client=Mock())
    container.skill_sync_transport = httpx2.MockTransport(github)
    service = container.skill_sync_github_service
    for token in ("first", "second"):
        dest = tmp_path / f"{token}.tar.gz"
        result = await service.download_tarball(
            owner="org", repo="repo", ref="main", access_token=token, dest_path=dest
        )
        assert result == sha
        assert dest.read_bytes() == tarball
        assert [str(req.url) for req in requests] == [commit_url, archive_url, download_url]
        assert [req.headers.get("Authorization") for req in requests] == [f"token {token}", f"token {token}", None]
        assert all("Cookie" not in req.headers for req in requests)
        requests.clear()


@pytest.mark.parametrize("interrupted", [False, True], ids=["complete", "read-error"])
async def test_download_tarball_stream_lifecycle(tmp_path: Path, interrupted: bool) -> None:
    sha = "a" * 40
    tarball = _make_tarball({"skills/hello/SKILL.md": b"# Hello"})
    dest = tmp_path / "archive.tar.gz"

    class ArchiveStream(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            midpoint = len(tarball) // 2
            assert not download_client.is_closed
            yield tarball[:midpoint]
            assert not download_client.is_closed
            if interrupted:
                raise httpx2.ReadError("Download interrupted")
            yield tarball[midpoint:]

        async def aclose(self) -> None:
            assert not download_client.is_closed
            self.closed = True

    stream = ArchiveStream()
    responses = [httpx2.Response(200, json={"sha": sha}), httpx2.Response(200, stream=stream)]
    pool = httpx2.MockTransport(Mock(side_effect=responses))
    commit_client = per_call_httpx2_client(pool)
    download_client = per_call_httpx2_client(pool)
    service = SkillSyncGitHubService(Mock(side_effect=[commit_client, download_client]))

    download = service.download_tarball(owner="org", repo="repo", ref="main", access_token="tok", dest_path=dest)
    if interrupted:
        with pytest.raises(GitHubDownloadError) as exc_info:
            await download
        assert exc_info.value.error_code == SkillSyncJobErrorCode.DOWNLOAD_FAILED
        assert isinstance(exc_info.value.__cause__, httpx2.ReadError)
    else:
        assert await download == sha
        assert dest.read_bytes() == tarball

    assert stream.closed
    assert commit_client.is_closed
    assert download_client.is_closed


@pytest.mark.parametrize(
    "status, error",
    [
        (401, SkillSyncJobErrorCode.GITHUB_AUTH_FAILED),
        (403, SkillSyncJobErrorCode.GITHUB_AUTH_FAILED),
        (429, SkillSyncJobErrorCode.GITHUB_RATE_LIMITED),
        (404, SkillSyncJobErrorCode.GITHUB_NOT_FOUND),
        (500, SkillSyncJobErrorCode.DOWNLOAD_FAILED),
    ],
)
async def test_download_tarball_commit_failure(tmp_path: Path, status: int, error: SkillSyncJobErrorCode) -> None:
    service = _service(httpx2.Response(status))
    with pytest.raises(GitHubDownloadError) as exc_info:
        await service.download_tarball(
            owner="o", repo="r", ref="main", access_token="tok", dest_path=tmp_path / "t.tar.gz"
        )
    assert exc_info.value.error_code == error


@pytest.mark.parametrize(
    "response, error",
    [
        (httpx2.Response(200, content=b"oversized"), SkillSyncJobErrorCode.DOWNLOAD_TOO_LARGE),
        (httpx2.ConnectError("connection refused"), SkillSyncJobErrorCode.DOWNLOAD_FAILED),
        (httpx2.Response(401), SkillSyncJobErrorCode.GITHUB_AUTH_FAILED),
    ],
)
async def test_download_tarball_stream_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx2.Response | httpx2.HTTPError,
    error: SkillSyncJobErrorCode,
) -> None:
    monkeypatch.setattr("registry.services.skill_sync_github_service.MAX_TARBALL_SIZE", 8)
    service = _service(httpx2.Response(200, json={"sha": "a" * 40}), response)
    with pytest.raises(GitHubDownloadError) as exc_info:
        await service.download_tarball(
            owner="o", repo="r", ref="main", access_token="tok", dest_path=tmp_path / "t.tar.gz"
        )
    assert exc_info.value.error_code == error


# ── extract_skill_folders ─────────────────────────────────────


def test_extract_basic_skill_folder(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/hello/SKILL.md": b"---\nname: hello\n---\nHello",
                "skills/hello/helper.py": b"print('hi')",
                "README.md": b"# Readme",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    folder = result.skill_folders[0]
    assert folder.root_relative_path == "skills/hello"
    assert folder.skill_md_path.exists()
    assert folder.skill_md_path.read_bytes() == b"---\nname: hello\n---\nHello"
    assert len(folder.aux_files) == 1
    assert folder.aux_files[0].relative_path == "helper.py"
    assert folder.aux_files[0].absolute_path.exists()
    assert folder.aux_files[0].absolute_path.read_bytes() == b"print('hi')"


def test_extract_preserves_executable_bit(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/hello/SKILL.md": b"---\nname: hello\n---\nHello",
                "skills/hello/run.sh": b"#!/bin/sh\necho hi",
                "skills/hello/notes.txt": b"just notes",
            },
            modes={"skills/hello/run.sh": 0o755, "skills/hello/notes.txt": 0o644},
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    aux_by_path = {aux.relative_path: aux for aux in result.skill_folders[0].aux_files}
    assert aux_by_path["run.sh"].is_executable is True
    assert aux_by_path["notes.txt"].is_executable is False


def test_extract_multiple_skill_folders(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/alpha/SKILL.md": b"---\nname: alpha\n---\nA",
                "skills/beta/SKILL.md": b"---\nname: beta\n---\nB",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 2
    names = {f.root_relative_path for f in result.skill_folders}
    assert names == {"skills/alpha", "skills/beta"}


def test_extract_skips_folder_without_skill_md(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/valid/SKILL.md": b"---\nname: valid\n---\nV",
                "skills/invalid/readme.md": b"# Not a skill",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    assert result.skill_folders[0].root_relative_path == "skills/valid"
    assert "skills/invalid" in result.skipped_paths


def test_extract_bare_files_under_path_skipped(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/bare-file.md": b"Not in a folder",
                "skills/deploy/SKILL.md": b"---\nname: deploy\n---\nD",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    assert "skills/bare-file.md" in result.skipped_paths


def test_extract_configured_path_root_skill_md_is_skipped(tmp_path):
    # A SKILL.md directly at the configured path root is a bare file, not a skill folder:
    # the path is a container, only its direct child folders can become skills.
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "my-skill/SKILL.md": b"---\nname: my-skill\n---\nM",
                "my-skill/scripts/run.sh": b"echo hi",
                "other/README.md": b"# Other",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["my-skill"], extraction_dir=extraction_dir)
    assert result.skill_folders == []
    assert "my-skill/SKILL.md" in result.skipped_paths
    assert "my-skill/scripts" in result.skipped_paths


def test_extract_root_skill_md_does_not_swallow_sibling_skill_folders(tmp_path):
    # Regression: a SKILL.md at the configured path root must not swallow its sibling skill
    # folders as auxiliary files — each direct child skill folder is recognized independently.
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/SKILL.md": b"---\nname: root\n---\nR",
                "skills/alpha/SKILL.md": b"---\nname: alpha\n---\nA",
                "skills/beta/SKILL.md": b"---\nname: beta\n---\nB",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    names = {f.root_relative_path for f in result.skill_folders}
    assert names == {"skills/alpha", "skills/beta"}
    assert "skills/SKILL.md" in result.skipped_paths


def test_extract_whole_repo_path_root_skill_md_does_not_swallow_folders(tmp_path):
    # paths=["."] treats the repo root as a container: a repo-root SKILL.md is skipped and each
    # top-level skill folder is recognized independently (exercises the root_key == "" branch).
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "SKILL.md": b"---\nname: root\n---\nR",
                "alpha/SKILL.md": b"---\nname: alpha\n---\nA",
                "beta/SKILL.md": b"---\nname: beta\n---\nB",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["."], extraction_dir=extraction_dir)
    names = {f.root_relative_path for f in result.skill_folders}
    assert names == {"alpha", "beta"}
    assert "SKILL.md" in result.skipped_paths


def test_extract_case_sensitive_skill_md(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/lower/skill.md": b"---\nname: lower\n---\nL",
                "skills/upper/SKILL.md": b"---\nname: upper\n---\nU",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    assert result.skill_folders[0].root_relative_path == "skills/upper"
    assert "skills/lower" in result.skipped_paths


def test_extract_recursive_aux_files(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/deploy/SKILL.md": b"---\nname: deploy\n---\nD",
                "skills/deploy/scripts/run.sh": b"#!/bin/bash",
                "skills/deploy/scripts/utils/helper.sh": b"helper",
                "skills/deploy/config.yml": b"key: val",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    assert len(result.skill_folders[0].aux_files) == 3
    aux_paths = {af.relative_path for af in result.skill_folders[0].aux_files}
    assert aux_paths == {"scripts/run.sh", "scripts/utils/helper.sh", "config.yml"}


@pytest.mark.parametrize(
    ("configured_path", "skill_root"),
    [(".claude/skills", ".claude/skills/review"), (".", "review")],
)
def test_extract_aux_paths_are_relative_to_the_skill_folder(tmp_path, configured_path, skill_root):
    """SkillFile.relativePath must not carry the repository path leading to the skill folder."""
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                f"{skill_root}/SKILL.md": b"---\nname: review\n---\nR",
                f"{skill_root}/scripts/fetch-pr-data": b"#!/bin/bash",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=[configured_path], extraction_dir=extraction_dir)
    folder = result.skill_folders[0]
    assert folder.root_relative_path == skill_root
    assert [aux.relative_path for aux in folder.aux_files] == ["scripts/fetch-pr-data"]
    assert folder.aux_files[0].absolute_path.read_bytes() == b"#!/bin/bash"


def test_extract_oversized_file_rejects_whole_folder(tmp_path, monkeypatch):
    monkeypatch.setattr("registry.services.skill_sync_github_service.MAX_SKILL_FILE_SIZE", 30)
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/big/SKILL.md": b"---\nname: big\n---\nB",
                "skills/big/huge.bin": b"x" * 50,
                "skills/small/SKILL.md": b"---\nname: small\n---\nS",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert len(result.skill_folders) == 1
    assert result.skill_folders[0].root_relative_path == "skills/small"
    assert "skills/big" in result.oversized_skill_paths


def test_extract_decompression_bomb(tmp_path, monkeypatch):
    monkeypatch.setattr("registry.services.skill_sync_github_service.MAX_EXTRACTED_SIZE", 10)
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/a/SKILL.md": b"x" * 6,
                "skills/a/big.txt": b"y" * 6,
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    with pytest.raises(GitHubDownloadError) as exc_info:
        service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert exc_info.value.error_code == SkillSyncJobErrorCode.DECOMPRESSION_BOMB


def test_extract_invalid_tarball(tmp_path):
    tarball_path = tmp_path / "bad.tar.gz"
    tarball_path.write_bytes(b"not a tarball")
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    with pytest.raises(GitHubDownloadError) as exc_info:
        service.extract_skill_folders(tarball_path, paths=["skills"], extraction_dir=extraction_dir)
    assert exc_info.value.error_code == SkillSyncJobErrorCode.EXTRACTION_FAILED


def test_extract_multiple_paths(tmp_path):
    tarball_path = tmp_path / "tarball.tar.gz"
    tarball_path.write_bytes(
        _make_tarball(
            {
                "skills/a/SKILL.md": b"---\nname: a\n---\nA",
                "docs/b/SKILL.md": b"---\nname: b\n---\nB",
                "other/c/SKILL.md": b"---\nname: c\n---\nC",
            }
        )
    )
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()
    service = SkillSyncGitHubService(Mock())
    result = service.extract_skill_folders(tarball_path, paths=["skills", "docs"], extraction_dir=extraction_dir)
    names = {f.root_relative_path for f in result.skill_folders}
    assert names == {"skills/a", "docs/b"}


# ── helpers ───────────────────────────────────────────────────


def test_strip_top_dir():
    assert _strip_top_dir("owner-repo-abc1234/skills/hello.md") == "skills/hello.md"
    assert _strip_top_dir("single") == ""
    assert _strip_top_dir("top/") == ""


def test_match_prefix():
    assert _match_prefix("skills/hello/SKILL.md", ["skills"]) == "skills"
    assert _match_prefix("docs/hello/SKILL.md", ["skills", "docs"]) == "docs"
    assert _match_prefix("other/hello.md", ["skills"]) is None
    assert _match_prefix("skills-extra/hello.md", ["skills"]) is None

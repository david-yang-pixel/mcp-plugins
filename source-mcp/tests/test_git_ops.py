from __future__ import annotations

import asyncio
import signal
from pathlib import Path

import anyio
import pytest

from source_mcp import git_ops
from source_mcp.git_ops import SourceError
from source_mcp.settings import Settings


def test_run_git_cancellation_kills_and_reaps_process_group(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    settings = Settings()
    killed: list[tuple[int, signal.Signals]] = []
    subprocess_kwargs: dict[str, object] = {}

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = 4321
            self.returncode: int | None = None
            self.finished = asyncio.Event()
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            await self.finished.wait()
            return self.returncode

        def kill(self) -> None:
            self.returncode = -signal.SIGKILL
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self.finished.set()

    async def exercise() -> None:
        fake_process = FakeProcess()

        async def create_subprocess_exec(*_args: object, **kwargs: object) -> FakeProcess:
            subprocess_kwargs.update(kwargs)
            return fake_process

        def killpg(pid: int, sig: signal.Signals) -> None:
            killed.append((pid, sig))
            assert sig == signal.SIGKILL
            fake_process.kill()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
        monkeypatch.setattr(git_ops.os, "killpg", killpg)

        task = asyncio.create_task(
            git_ops.run_git(tmp_path, "status", settings=settings)
        )
        await asyncio.sleep(0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert killed == [(fake_process.pid, signal.SIGKILL)]
        assert fake_process.finished.is_set()

    anyio.run(exercise)

    assert subprocess_kwargs["start_new_session"] is True


@pytest.mark.parametrize("command", ["show", "fetch"])
def test_run_git_bounds_utf8_and_only_stops_read_only_commands(monkeypatch, tmp_path, command):
    import sys

    marker = tmp_path / "completed"
    create_process = asyncio.create_subprocess_exec
    code = (
        "import os, pathlib, sys, time; "
        "os.write(1, ('é' * 20 + '\\n').encode()); "
        "time.sleep(.2); pathlib.Path(sys.argv[1]).touch()"
    )

    async def start(*_args, **kwargs):
        return await create_process(sys.executable, "-c", code, str(marker), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    settings = Settings(_env_file=None)
    status, output, stderr = anyio.run(
        lambda: git_ops.run_git(tmp_path, command, settings=settings, max_output=3)
    )
    assert (status, output, stderr) == (0, "ééé" + git_ops._TRUNCATION_MARKER, "")
    assert marker.exists() == (command == "fetch")


def test_search_cache_evicts_least_recent_results_by_entries_and_bytes(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(git_ops, "_SEARCH_CACHE", OrderedDict())
    monkeypatch.setattr(git_ops, "_SEARCH_CACHE_SIZES", {})
    monkeypatch.setattr(git_ops, "_SEARCH_CACHE_SIZE", 0)
    monkeypatch.setattr(git_ops, "_SEARCH_CACHE_ENTRIES", 2)
    value = git_ops._index_grep("result", "fixed", None)
    for name in ("first", "second"):
        git_ops._remember_search((name,), value)
    git_ops._SEARCH_CACHE.move_to_end(("first",))
    git_ops._remember_search(("third",), value)
    assert list(git_ops._SEARCH_CACHE) == [("first",), ("third",)]

    monkeypatch.setattr(git_ops, "_SEARCH_CACHE_BYTES", git_ops._SEARCH_CACHE_SIZE)
    git_ops._remember_search(("new",), git_ops._index_grep("longer result", "fixed", None))
    assert list(git_ops._SEARCH_CACHE) == [("new",)]
    assert git_ops._SEARCH_CACHE_SIZE <= git_ops._SEARCH_CACHE_BYTES


def test_search_source_disables_lazy_fetch_and_reports_missing_blobs(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    settings = Settings()
    lazy_fetch_modes: list[bool] = []

    async def ensure_repo(_repo: str, _settings: Settings) -> Path:
        return tmp_path

    async def resolve_ref(_repo: str, _ref: str, _settings: Settings, **_kwargs: object) -> dict[str, str]:
        return {"repo": "dify", "ref": "runtime-ref", "commit": "a" * 40}

    async def run_git(
        _path: Path,
        *_args: str,
        settings: Settings,
        max_output: int,
        timeout_seconds: float | None = None,
        use_github_token: bool = True,
        allow_lazy_fetch: bool = True,
    ) -> tuple[int, str, str]:
        del settings, max_output, timeout_seconds, use_github_token
        lazy_fetch_modes.append(allow_lazy_fetch)
        return 128, "", "warning: lazy fetching disabled; some objects may not be available"

    monkeypatch.setattr(git_ops, "ensure_repo", ensure_repo)
    monkeypatch.setattr(git_ops, "_resolve_ref", resolve_ref)
    monkeypatch.setattr(git_ops, "run_git", run_git)

    async def search() -> None:
        await git_ops.search_source(
            repo="dify",
            ref="runtime",
            pattern="needle",
            glob=None,
            limit=10,
            settings=settings,
        )

    with pytest.raises(SourceError) as exc_info:
        anyio.run(search)

    assert lazy_fetch_modes == [False]
    assert exc_info.value.code == "REPO_BLOBS_MISSING"


@pytest.mark.parametrize(
    ("configured_concurrency", "expected_max_active"),
    [(None, 1), ("2", 2)],
)
def test_full_repo_searches_respect_configured_concurrency(
    monkeypatch,
    tmp_path,
    configured_concurrency,
    expected_max_active,
):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    if configured_concurrency is None:
        monkeypatch.delenv("SOURCE_MCP_FULL_REPO_SEARCH_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv(
            "SOURCE_MCP_FULL_REPO_SEARCH_CONCURRENCY",
            configured_concurrency,
        )
    settings = Settings()

    async def ensure_repo(_repo: str, _settings: Settings) -> Path:
        return tmp_path

    async def resolve_ref(_repo: str, _ref: str, _settings: Settings, **_kwargs: object) -> dict[str, str]:
        return {"repo": "dify", "ref": "runtime-ref", "commit": "a" * 40}

    async def exercise() -> int:
        active = 0
        max_active = 0

        async def run_git(
            _path: Path,
            *_args: str,
            settings: Settings,
            max_output: int,
            timeout_seconds: float | None = None,
            use_github_token: bool = True,
            allow_lazy_fetch: bool = True,
        ) -> tuple[int, str, str]:
            nonlocal active, max_active
            del settings, max_output, timeout_seconds, use_github_token, allow_lazy_fetch
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            return 0, "match", ""

        monkeypatch.setattr(git_ops, "ensure_repo", ensure_repo)
        monkeypatch.setattr(git_ops, "_resolve_ref", resolve_ref)
        monkeypatch.setattr(git_ops, "run_git", run_git)

        await asyncio.gather(
            git_ops.search_source(
                repo="dify",
                ref="runtime",
                pattern="first",
                glob=None,
                limit=10,
                settings=settings,
            ),
            git_ops.search_source(
                repo="dify",
                ref="runtime",
                pattern="second",
                glob="**/*",
                limit=10,
                settings=settings,
            ),
        )
        return max_active

    assert anyio.run(exercise) == expected_max_active


def test_rev_parse_preserves_remote_lookup_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify-billing")
    settings = Settings()
    calls: list[tuple[str, ...]] = []

    async def ensure_repo(_repo: str, _settings: Settings) -> Path:
        return tmp_path

    async def can_auto_fetch(_path: Path, _repo: str, _settings: Settings) -> bool:
        return True

    async def configure_origin(_path: Path, _repo: str, _settings: Settings) -> None:
        return None

    async def run_git(
        _path: Path,
        *args: str,
        settings: Settings,
        max_output: int,
        timeout_seconds: float | None = None,
        use_github_token: bool = True,
    ) -> tuple[int, str, str]:
        del settings, max_output, timeout_seconds, use_github_token
        calls.append(args)
        if args[0] == "rev-parse":
            return 1, "", ""
        return 128, "", "remote transport failed"

    monkeypatch.setattr(git_ops, "ensure_repo", ensure_repo)
    monkeypatch.setattr(git_ops, "_can_auto_fetch", can_auto_fetch)
    monkeypatch.setattr(git_ops, "_configure_origin_url", configure_origin)
    monkeypatch.setattr(git_ops, "run_git", run_git)

    async def resolve() -> None:
        await git_ops.rev_parse(
            "dify-billing",
            "release-20260708.1",
            settings,
        )

    with pytest.raises(SourceError) as exc_info:
        anyio.run(resolve)

    assert exc_info.value.code == "GIT_FETCH_FAILED"
    assert any(call[0] == "ls-remote" for call in calls)


def test_rev_parse_uses_one_remote_lookup_to_confirm_missing_ref(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify-billing")
    settings = Settings()
    calls: list[tuple[str, ...]] = []
    timeouts: list[float | None] = []

    async def ensure_repo(_repo: str, _settings: Settings) -> Path:
        return tmp_path

    async def can_auto_fetch(_path: Path, _repo: str, _settings: Settings) -> bool:
        return True

    async def configure_origin(_path: Path, _repo: str, _settings: Settings) -> None:
        return None

    async def run_git(
        _path: Path,
        *args: str,
        settings: Settings,
        max_output: int,
        timeout_seconds: float | None = None,
        use_github_token: bool = True,
    ) -> tuple[int, str, str]:
        del settings, max_output, use_github_token
        calls.append(args)
        timeouts.append(timeout_seconds)
        if args[0] in ("rev-parse", "show-ref"):
            return 1, "", ""
        if args[0] == "ls-remote":
            return 2, "", ""
        raise AssertionError(f"unexpected Git command: {args}")

    monkeypatch.setattr(git_ops, "ensure_repo", ensure_repo)
    monkeypatch.setattr(git_ops, "_can_auto_fetch", can_auto_fetch)
    monkeypatch.setattr(git_ops, "_configure_origin_url", configure_origin)
    monkeypatch.setattr(git_ops, "run_git", run_git)

    async def resolve() -> None:
        await git_ops.rev_parse(
            "dify-billing",
            "release-20260708.1",
            settings,
        )

    with pytest.raises(SourceError) as exc_info:
        anyio.run(resolve)

    assert exc_info.value.code == "REF_NOT_FOUND"
    assert [call[0] for call in calls].count("ls-remote") == 1
    assert all(call[0] != "fetch" for call in calls)
    ls_remote_index = next(index for index, call in enumerate(calls) if call[0] == "ls-remote")
    assert timeouts[ls_remote_index] == 20.0


def test_rev_parse_retries_default_git_credentials_after_rejected_token(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify-billing")
    monkeypatch.setenv("SOURCE_MCP_GITHUB_TOKEN", "rejected-token")
    settings = Settings()
    auth_modes: list[bool] = []

    async def ensure_repo(_repo: str, _settings: Settings) -> Path:
        return tmp_path

    async def can_auto_fetch(_path: Path, _repo: str, _settings: Settings) -> bool:
        return True

    async def configure_origin(_path: Path, _repo: str, _settings: Settings) -> None:
        return None

    async def run_git(
        _path: Path,
        *args: str,
        settings: Settings,
        max_output: int,
        timeout_seconds: float | None = None,
        use_github_token: bool = True,
    ) -> tuple[int, str, str]:
        del settings, max_output, timeout_seconds
        if args[0] in ("rev-parse", "show-ref"):
            return 1, "", ""
        assert args[0] == "ls-remote"
        auth_modes.append(use_github_token)
        if use_github_token:
            return 128, "", "The requested URL returned error: 403"
        return 2, "", ""

    monkeypatch.setattr(git_ops, "ensure_repo", ensure_repo)
    monkeypatch.setattr(git_ops, "_can_auto_fetch", can_auto_fetch)
    monkeypatch.setattr(git_ops, "_configure_origin_url", configure_origin)
    monkeypatch.setattr(git_ops, "run_git", run_git)

    async def resolve() -> None:
        await git_ops.rev_parse("dify-billing", "release-20260708.1", settings)

    with pytest.raises(SourceError) as exc_info:
        anyio.run(resolve)

    assert exc_info.value.code == "REF_NOT_FOUND"
    assert auth_modes == [True, False]


def test_git_env_restores_home_without_rejected_token(monkeypatch):
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("SOURCE_MCP_GITHUB_TOKEN", "rejected-token")
    monkeypatch.setenv("GIT_ASKPASS", "/tmp/rejected-askpass")
    settings = Settings()

    env = git_ops._git_env(settings, use_github_token=False)

    assert env["HOME"] == str(Path.home())
    assert "SOURCE_MCP_GITHUB_TOKEN" not in env
    assert "GIT_ASKPASS" not in env


def test_git_env_can_disable_lazy_blob_fetch(monkeypatch):
    monkeypatch.delenv("GIT_NO_LAZY_FETCH", raising=False)
    settings = Settings()

    env = git_ops._git_env(settings, allow_lazy_fetch=False)

    assert env["GIT_NO_LAZY_FETCH"] == "1"


def test_grep_index_preserves_paths_and_excludes_partial_rows():
    tree = "a" * 40
    first = f"{tree}:a:b\nfile\0" + "12\0命中\n"
    last = f"{tree}:other\0" + "13\0" + "a" * 800
    output = first + "--\n" + last
    result = git_ops._index_grep(output, "fixed", None)
    assert not result.truncated and result.file_count == 2
    assert git_ops._grep_record(output, result.offsets[0], tree) == ("a:b\nfile", 12, "命中")
    record = git_ops._grep_record(output, result.offsets[1], tree)
    assert git_ops._match_entry(*record, 0, {})["text_truncated"]
    for partial in (last, last[:15], last[:last.index("\0") + 2]):
        result = git_ops._index_grep(first + partial + git_ops._TRUNCATION_MARKER, "fixed", None)
        assert result.truncated and len(result.offsets) == result.file_count == 1


def test_same_commit_and_glob_share_grep_but_paginate_independently(monkeypatch, tmp_path):
    settings = Settings(_env_file=None)
    tree = "b" * 40
    calls = 0

    async def ensure(*args):
        return tmp_path

    async def resolve(*args, **kwargs):
        return {"commit": tree}

    async def grep(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return 0, "".join(f"{tree}:api/f\0{n}\0hit {n}\n" for n in range(1, 21)), ""

    monkeypatch.setattr(git_ops, "ensure_repo", ensure)
    monkeypatch.setattr(git_ops, "_resolve_ref", resolve)
    monkeypatch.setattr(git_ops, "run_git", grep)

    async def exercise():
        return await asyncio.gather(*(
            git_ops.search_source(repo="sample", ref="HEAD", pattern="hit", glob="api/**",
                                  offset=i, limit=1, settings=settings, include_matches=True)
            for i in range(12)
        ))

    pages = anyio.run(exercise)
    assert calls == 1
    assert [p["matches"][0]["line"] for p in pages] == list(range(1, 13))
    assert all(p["total_matches"] == 20 and p["files_with_matches"] == 1 for p in pages)

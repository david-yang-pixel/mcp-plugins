from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import shutil
import signal
import sys
import time
import weakref
from array import array
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Optional

from .errors import SourceError
from .settings import Settings


_SSH_URL_RE = re.compile(r"^git@github\.com:(.+)$")
_TAG_LIKE_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-_].*)?$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FULL_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_PERL_ONLY_RE_PATTERN = re.compile(r"(\(\?|\\[dD]|[*+?}]\?)")
_INLINE_CASE_FLAG = "(?i)"
SEARCH_MODES = ("auto", "fixed", "regex", "perl")
DIFF_MODES = ("stat", "name-status", "patch")
_MAX_SEARCH_CONTEXT = 10
_MAX_READ_BYTES = 120_000
MAX_REFRESH_REPOS = 64
_MAX_REFRESH_REFS = 20
_MAX_CHANGED_REF_SAMPLE = 20
_DEFAULT_SEARCH_LIMIT = 30
_MAX_SEARCH_LIMIT = 200
_SEARCH_OUTPUT_CAP = 4_000_000
_SEARCH_CACHE_ENTRIES = 64
_SEARCH_CACHE_BYTES = 16 * 1024 * 1024
_MAINTENANCE_CONCURRENCY = 3
_BRANCH_RETRY_SECONDS = 30
_LOCKFILE_PATHSPECS = tuple(
    f":(exclude,glob)**/{name}" for name in (
        "Cargo.lock", "composer.lock", "Gemfile.lock", "go.sum", "package-lock.json",
        "npm-shrinkwrap.json", "Pipfile.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "yarn.lock",
    )
)
_MAX_MATCH_TEXT = 500
_DEFAULT_TREE_LIMIT = 200
_MAX_TREE_LIMIT = 1000
_TREE_OUTPUT_CAP = 16_000_000
_MAX_TAG_LIMIT = 200
_TRUNCATION_MARKER = "\n\n... (output truncated)"
# Optional component prefix ("dify-3.13.2", "backend/2.3.2", "redhat-chart-3.9.8-run-1"),
# optional v, then a dotted version and an optional suffix.
_VERSION_TAG_RE = re.compile(
    r"^(?P<prefix>[A-Za-z][A-Za-z0-9._-]*?[-/_])?[vV]?(\d+(?:\.\d+){1,3})(?:[-+._]?(.*))?$"
)
_PRERELEASE_RE = re.compile(r"^(alpha|beta|rc|pre|preview|dev|a|b)(?![a-z])", re.IGNORECASE)
_GREP_PATTERN_ERROR_MARKERS = (
    "fatal: -e option",
    "invalid regular expression",
    "unmatched",
    "invalid content of",
)
_MISSING_BLOB_ERROR_MARKERS = (
    "lazy fetching disabled",
    "promisor remote",
)
_PCRE_UNAVAILABLE_MARKERS = (
    "perl-compatible regexes",
    "use_libpcre",
)
_MISSING_REMOTE_COMMIT_MARKERS = (
    "not our ref",
    "couldn't find remote ref",
    "no such remote ref",
    "unadvertised object",
)
_FULL_REPO_SEARCH_SEMAPHORE: asyncio.Semaphore | None = None
_FULL_REPO_SEARCH_SEMAPHORE_LIMIT: int | None = None
_FULL_REPO_SEARCH_SEMAPHORE_LOOP: asyncio.AbstractEventLoop | None = None
_REPO_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)
_BACKGROUND_STATE: dict[str, dict[str, Any]] = {}
_BACKGROUND_RUN: dict[str, Any] = {}
_LOG = logging.getLogger("source_mcp.background")


def _full_repo_search_semaphore(settings: Settings) -> asyncio.Semaphore:
    global _FULL_REPO_SEARCH_SEMAPHORE
    global _FULL_REPO_SEARCH_SEMAPHORE_LIMIT
    global _FULL_REPO_SEARCH_SEMAPHORE_LOOP

    loop = asyncio.get_running_loop()
    limit = settings.full_repo_search_concurrency
    if (
        _FULL_REPO_SEARCH_SEMAPHORE is None
        or _FULL_REPO_SEARCH_SEMAPHORE_LIMIT != limit
        or _FULL_REPO_SEARCH_SEMAPHORE_LOOP is not loop
    ):
        _FULL_REPO_SEARCH_SEMAPHORE = asyncio.Semaphore(limit)
        _FULL_REPO_SEARCH_SEMAPHORE_LIMIT = limit
        _FULL_REPO_SEARCH_SEMAPHORE_LOOP = loop
    return _FULL_REPO_SEARCH_SEMAPHORE


def _repo_lock(repo: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _REPO_LOCKS.setdefault(loop, {})
    lock = locks.get(repo)
    if lock is None:
        lock = locks[repo] = asyncio.Lock()
    return lock


def unknown_repo_message(settings: Settings, repo: str) -> str:
    configured = settings.repo_names
    message = (
        f"unknown repo: {repo}. Configured repos: {', '.join(configured) or '(none)'}."
    )
    hints = _repo_hint_lines(settings, repo)
    if hints:
        message += " Hint: " + " ".join(hints)
    message += (
        " To add a repository, append its GitHub name (github.com/langgenius/<name>) to "
        "SOURCE_MCP_REPOS (comma-separated) in source-mcp/deploy/runtime.json; repos "
        "outside langgenius also need a clone URL in SOURCE_MCP_REPO_URLS."
    )
    return message


def _repo_hint_lines(settings: Settings, repo: str) -> list[str]:
    hints = {str(key).lower(): value for key, value in settings.repo_hints.items()}
    key = repo.strip().lower()
    hint = hints.get(key)
    if hint is None and key.startswith("dify-"):
        hint = hints.get(key.removeprefix("dify-"))
    if hint is None:
        return []
    if isinstance(hint, str):
        return [hint]
    entries = hint if isinstance(hint, list) else [hint]
    lines: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            lines.append(entry)
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("repo"), str):
            continue
        target = entry["repo"]
        paths = [str(item) for item in entry.get("paths") or [] if str(item).strip()]
        where = f"repo {target}"
        if paths:
            where = f"{', '.join(paths)} in repo {target}"
        status = "configured" if target in settings.repo_names else "not configured here"
        note = str(entry.get("note") or "").strip()
        if note:
            status += f"; {note}"
        lines.append(f"{repo!r} is located at {where} ({status}).")
    return lines


def repo_path(settings: Settings, repo: str) -> Path:
    if repo not in settings.repo_names:
        raise SourceError("UNKNOWN_REPO", unknown_repo_message(settings, repo))
    base = Path(settings.repos_base_dir).resolve()
    path = (base / repo).resolve()
    if not str(path).startswith(str(base)):
        raise SourceError("BAD_REPO_PATH", f"repo escapes base dir: {repo}")
    return path


def is_git_repo(path: Path) -> bool:
    return path.exists() and ((path / "HEAD").is_file() or (path / ".git").exists())


async def run_git(
    path: Path,
    *args: str,
    settings: Settings,
    max_output: int = 30000,
    timeout_seconds: Optional[float] = None,
    use_github_token: bool = True,
    allow_lazy_fetch: bool = True,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(path), *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_git_env(
            settings,
            use_github_token=use_github_token,
            allow_lazy_fetch=allow_lazy_fetch,
        ),
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    # Mutating commands still run to completion when their output is capped.
    stop_at_cap = args[0] in {"grep", "show", "diff", "log", "ls-tree", "tag", "for-each-ref"}
    stopped = False

    def stop_read() -> None:
        nonlocal stopped
        if proc.returncode is None:
            stopped = True
            _kill_process_group(proc)

    stdout = asyncio.create_task(_read_stream(proc.stdout, max_output, stop_read if stop_at_cap else None))
    stderr = asyncio.create_task(_read_stream(proc.stderr, 32_000))
    try:
        async with asyncio.timeout(timeout_seconds or settings.git_timeout_seconds):
            await asyncio.gather(asyncio.shield(stdout), asyncio.shield(stderr))
            await proc.wait()
    except TimeoutError:
        _kill_process_group(proc)
        await asyncio.gather(stdout, stderr)
        await proc.wait()
        return 124, stdout.result(), "git command timed out"
    except asyncio.CancelledError:
        _kill_process_group(proc)
        await asyncio.shield(asyncio.gather(stdout, stderr, proc.wait()))
        raise
    code = proc.returncode or 0
    return (0 if stopped and code == -signal.SIGKILL else code), stdout.result(), stderr.result()


async def _read_stream(
    stream: asyncio.StreamReader, max_chars: int, on_truncate: Callable[[], None] | None = None
) -> str:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    parts: list[str] = []
    remaining = max_chars
    truncated = False
    while True:
        chunk = await stream.read(64 * 1024)
        if not truncated:
            text = decoder.decode(chunk, final=not chunk)
            if len(text) > remaining:
                parts.extend((text[:remaining], _TRUNCATION_MARKER))
                truncated = True
                if on_truncate is not None:
                    on_truncate()
            elif text:
                parts.append(text)
                remaining -= len(text)
        if not chunk:
            return "".join(parts)


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()


async def ensure_repo(repo: str, settings: Settings) -> Path:
    path = repo_path(settings, repo)
    if is_git_repo(path):
        return path
    async with _repo_lock(repo):
        if not is_git_repo(path):
            await _clone_repo(path, repo, settings)
    return path


async def refresh_repo(
    repo: str,
    settings: Settings,
    *,
    refs: Optional[list[str]] = None,
    deepen: Optional[int] = None,
    unshallow: bool = False,
) -> dict[str, Any]:
    path = repo_path(settings, repo)
    async with _repo_lock(repo):
        return await _refresh_repo_locked(
            path, repo, settings, refs=refs, deepen=deepen, unshallow=unshallow
        )


async def _refresh_repo_locked(
    path: Path,
    repo: str,
    settings: Settings,
    *,
    refs: Optional[list[str]],
    deepen: Optional[int],
    unshallow: bool,
) -> dict[str, Any]:
    if not is_git_repo(path):
        await _clone_repo(path, repo, settings)
        message = "cloned"
    elif await _can_auto_fetch(path, repo, settings):
        message = "fetched"
    elif refs or deepen or unshallow:
        raise SourceError(
            "GIT_FETCH_UNAVAILABLE",
            f"{repo} has no fetchable origin; refs/deepen/unshallow cannot be applied",
        )
    else:
        return await status_for_repo(repo, settings, message="local-only")

    await _configure_origin(path, repo, settings)
    before = await _repo_snapshot(path, settings)
    shallow_before = await is_shallow_repo(path, settings)
    history_args: list[str] = []
    if shallow_before and unshallow:
        history_args = ["--unshallow"]
    elif shallow_before and deepen:
        history_args = [f"--deepen={deepen}"]
    if message == "fetched" or history_args:
        code, _, err = await run_git(
            path, "fetch", "--all", "--prune", "--tags", "--force", *history_args,
            settings=settings,
            max_output=8000,
            timeout_seconds=settings.git_history_timeout_seconds if history_args else None,
        )
        if code != 0:
            raise SourceError("GIT_FETCH_FAILED", f"{repo}: {err.strip()}")
        _mark_full_fetch(path)

    ref_results = [await _ensure_ref_present(path, repo, ref, settings) for ref in refs or []]
    data = await status_for_repo(repo, settings, message=message)
    data["changes"] = _snapshot_changes(before, await _repo_snapshot(path, settings))
    data["changed"] = data["changes"]["total"] > 0
    if ref_results:
        data["refs"] = ref_results
    warnings: list[str] = []
    if data["shallow"]:
        warnings.append(
            "repository is still a shallow clone: only commits reachable from fetched "
            "branch/tag tips are available and source_log history is truncated; pass "
            "refs=[<full commit SHA>] to fetch a pinned commit, or deepen/unshallow for history"
        )
    if (deepen or unshallow) and not shallow_before:
        warnings.append("repository already has full history; deepen/unshallow had no effect")
    if message == "fetched" and not data["changed"]:
        warnings.append("fetch succeeded but no local ref or history changed")
    if any(item["status"] == "not_found" for item in ref_results):
        warnings.append("some requested refs were not found on origin")
    data["warnings"] = warnings
    return data


async def refresh_repos(
    settings: Settings,
    repos: Optional[list[str]] = None,
    *,
    refs: Optional[list[str]] = None,
    deepen: Optional[int] = None,
    unshallow: bool = False,
) -> list[dict[str, Any]]:
    if repos is not None and len(repos) > MAX_REFRESH_REPOS:
        raise SourceError("BAD_ARGUMENT", f"repos accepts at most {MAX_REFRESH_REPOS} items")
    names = repos or settings.repo_names
    if refs:
        if len(refs) > _MAX_REFRESH_REFS:
            raise SourceError("BAD_ARGUMENT", f"refs accepts at most {_MAX_REFRESH_REFS} items")
        for ref in refs:
            _reject_bad_ref(ref)
    if (refs or deepen or unshallow) and (not repos or len(repos) != 1):
        raise SourceError(
            "BAD_ARGUMENT",
            "refs, deepen and unshallow require exactly one repo in repos",
        )
    if deepen is not None and not 1 <= deepen <= 100_000:
        raise SourceError("BAD_ARGUMENT", "deepen must be between 1 and 100000")
    if len(names) == 1:
        return [
            await refresh_repo(names[0], settings, refs=refs, deepen=deepen, unshallow=unshallow)
        ]
    # With several repos one failure (e.g. a clone without access) must not hide the others.
    async def refresh(repo: str) -> dict[str, Any]:
        return {**await refresh_repo(repo, settings), "ok": True}

    return await _run_repo_tasks(list(dict.fromkeys(names)), refresh)


async def status_for_repos(settings: Settings, *, detail: bool = True) -> list[dict[str, Any]]:
    async def status(repo: str) -> dict[str, Any]:
        return await status_for_repo(repo, settings, detail=detail)

    return await _run_repo_tasks(settings.repo_names, status)


async def _run_repo_tasks(
    names: list[str], operation: Callable[[str], Awaitable[dict[str, Any]]]
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(_MAINTENANCE_CONCURRENCY)

    async def run(repo: str) -> dict[str, Any]:
        async with semaphore:
            try:
                return await operation(repo)
            except Exception as exc:  # individual repo failures are reported in order
                return _repo_error_entry(repo, exc)

    return await asyncio.gather(*(run(repo) for repo in names))


def _repo_error_entry(repo: str, error: Exception) -> dict[str, Any]:
    if isinstance(error, SourceError):
        return {"repo": repo, "ok": False, "code": error.code, "error": error.message}
    return {"repo": repo, "ok": False, "code": "INTERNAL_ERROR", "error": str(error)}


async def status_for_repo(
    repo: str,
    settings: Settings,
    *,
    message: str = "",
    detail: bool = True,
) -> dict[str, Any]:
    path = repo_path(settings, repo)
    cloned = is_git_repo(path)
    data: dict[str, Any] = {
        "repo": repo,
        "path": str(path),
        "cloned": cloned,
        "message": message,
        "full_history": settings.is_full_history_repo(repo),
        "background_refresh": background_refresh_status(repo, settings),
    }
    if not cloned:
        return data
    default_ref = await default_branch_ref(path, settings)
    code, out, _ = await run_git(
        path, "log", "-1", "--format=%H %cI", f"refs/remotes/{default_ref}",
        settings=settings,
        max_output=2000,
    )
    parts = out.split() if code == 0 else []
    # The default branch as last fetched, not the checked-out HEAD (which is
    # whatever the clone started on and is never moved by fetches).
    data["commit"] = parts[0] if parts else None
    data["default_branch_committed_at"] = parts[1] if len(parts) > 1 else None
    full_fetch = _full_fetch_mtime(path)
    last_fetch = full_fetch if full_fetch is not None else _fetch_head_mtime(path)
    data["last_fetch_at"] = last_fetch
    data["last_fetch_at_iso"] = _iso(last_fetch)
    # "full" = last `fetch --all`; "fetch_head" = any fetch, possibly a single ref.
    data["last_fetch_kind"] = "full" if full_fetch is not None else ("fetch_head" if last_fetch else None)
    interval = settings.background_refresh_seconds
    if interval > 0:
        data["stale_after_seconds"] = interval * 2
        data["stale"] = last_fetch is None or (time.time() - last_fetch) > interval * 2
    else:
        data["stale_after_seconds"] = None
        data["stale"] = None
    data["default_branch_ref"] = default_ref
    data["shallow"] = await is_shallow_repo(path, settings)
    if code == 128 and not (path / ".git").exists() and not (path / "objects").is_dir():
        raise SourceError("REF_NOT_FOUND", f"ref not found in {repo}: HEAD")
    if not detail:
        return data
    code, head_ref, _ = await run_git(
        path, "rev-parse", "--abbrev-ref", "HEAD", settings=settings, max_output=2000
    )
    data["head_ref"] = head_ref.strip() if code == 0 else None
    data["head_commit"] = await _verify_commit(path, "HEAD", settings)
    if data["head_commit"] is None:
        raise SourceError("REF_NOT_FOUND", f"ref not found in {repo}: HEAD")
    refspecs = await fetch_refspecs(path, settings)
    data["fetch_refspecs"] = refspecs
    wanted = _desired_fetch_refspec(default_ref.removeprefix("origin/"), settings)
    data["fetch_refspec_ok"] = None if wanted is None else refspecs == [wanted]
    code, tags, _ = await run_git(path, "tag", "-l", settings=settings, max_output=1_000_000)
    data["tag_count"] = len([line for line in tags.splitlines() if line.strip()]) if code == 0 else 0
    return data


async def default_branch_ref(path: Path, settings: Settings) -> str:
    return "origin/" + (await _known_default_branch(path, settings) or "main")


async def _verify_commit(path: Path, ref: str, settings: Settings) -> str | None:
    code, out, _ = await run_git(
        path, "rev-parse", "--verify", "-q", "--end-of-options", f"{ref}^{{commit}}",
        settings=settings, max_output=2000,
    )
    return out.strip() if code == 0 else None


async def _local_ref(
    path: Path, ref: str, settings: Settings, *, target: str | None = None
) -> str | None:
    target = target or await _preferred_ref(path, ref, settings)
    commit = await _verify_commit(path, target, settings)
    if commit is None and target != ref:
        return await _verify_commit(path, ref, settings)
    return commit


async def rev_parse(repo: str, ref: str, settings: Settings) -> str:
    _reject_bad_ref(ref)
    path = await ensure_repo(repo, settings)
    target = await _preferred_ref(path, ref, settings)
    branch = _tracking_branch(target)
    if branch is not None:
        await _refresh_branch_on_use(path, repo, branch, settings)
    commit = await _local_ref(path, ref, settings, target=target)
    if commit is None and branch is None:
        async with _repo_lock(repo):
            commit = await _local_ref(path, ref, settings)
            if commit is None and await _can_auto_fetch(path, repo, settings):
                await _configure_origin_url(path, repo, settings)
                if _FULL_COMMIT_SHA_RE.fullmatch(ref):
                    await _fetch_commit(path, ref, settings)
                else:
                    await _fetch_ref(path, ref, settings)
                commit = await _local_ref(path, ref, settings)
    if commit is None:
        raise SourceError("REF_NOT_FOUND", await _ref_not_found_message(path, repo, ref, "", settings))
    return commit


async def resolve_ref_candidates(
    repo: str, refs: list[str], settings: Settings
) -> tuple[Optional[str], str, str]:
    """Resolve all local candidates before probing origin for missing candidates."""
    if not refs:
        return None, "", ""
    for ref in refs:
        _reject_bad_ref(ref)
    path = await ensure_repo(repo, settings)
    local = await _first_local_candidate(path, refs, settings)
    if local is None:
        async with _repo_lock(repo):
            local = await _first_local_candidate(path, refs, settings)
            if local is None and await _can_auto_fetch(path, repo, settings):
                await _configure_origin_url(path, repo, settings)
                patterns = list(dict.fromkeys(name for ref in refs for name in _remote_ref_names(ref)))
                advertised, use_token = await _lookup_remote_refs(path, patterns, settings)
                for ref in refs:
                    fetched = await _fetch_advertised_ref(path, ref, advertised, use_token, settings)
                    if not fetched and _FULL_COMMIT_SHA_RE.fullmatch(ref):
                        fetched = await _fetch_commit(path, ref, settings)
                    if fetched:
                        commit = await _local_ref(path, ref, settings)
                        if commit is not None:
                            return ref, commit, ""
    if local is not None:
        ref, target, commit = local
        if (branch := _tracking_branch(target)) is not None:
            await _refresh_branch_on_use(path, repo, branch, settings)
            commit = await _local_ref(path, ref, settings, target=target) or commit
        return ref, commit, ""
    message = await _ref_not_found_message(path, repo, refs[-1], "", settings)
    return None, "", message


async def _first_local_candidate(
    path: Path, refs: list[str], settings: Settings
) -> tuple[str, str, str] | None:
    for ref in refs:
        target = await _preferred_ref(path, ref, settings)
        commit = await _local_ref(path, ref, settings, target=target)
        if commit is not None:
            return ref, target, commit
    return None


_REF_EXPRESSION_CHARS = ("^", "~", ":", "@{", "..")
_BRANCH_FETCHED_AT: dict[tuple[str, str], float] = {}
_BRANCH_CHECKED_AT: dict[tuple[str, str], float] = {}
_BRANCH_RETRY_AT: dict[tuple[str, str], float] = {}
_DEFAULT_BRANCHES: dict[Path, str] = {}


def _tracking_branch(ref: str) -> str | None:
    if ref.startswith(("refs/remotes/origin/", "origin/")):
        branch = ref.removeprefix("refs/remotes/").removeprefix("origin/")
        if branch and not any(token in branch for token in _REF_EXPRESSION_CHARS):
            return branch
    return None


async def _refresh_branch_on_use(
    path: Path, repo: str, branch: str, settings: Settings
) -> None:
    default_branch = await _known_default_branch(path, settings) or "main"
    if branch == "HEAD":
        branch = default_branch
    is_default = branch == default_branch
    if settings.fetch_all_branches and not is_default:
        return
    key = (str(path), branch)
    ttl = settings.default_branch_ttl_seconds if is_default else settings.fetch_ttl_seconds

    def due() -> bool:
        now = time.monotonic()
        refreshed_at = max(_BRANCH_FETCHED_AT.get(key, -float("inf")), _BRANCH_CHECKED_AT.get(key, -float("inf")))
        return now >= _BRANCH_RETRY_AT.get(key, 0.0) and now - refreshed_at >= ttl

    if not due():
        return
    async with _repo_lock(repo):
        if not due():
            return
        try:
            if await _can_auto_fetch(path, repo, settings):
                await _configure_origin_url(path, repo, settings)
                source = f"refs/heads/{branch}"
                advertised, use_token = await _lookup_remote_refs(path, [source], settings)
                if source in advertised:
                    dest = f"refs/remotes/origin/{branch}"
                    if is_default and advertised[source] == await _verify_commit(path, dest, settings):
                        _BRANCH_CHECKED_AT[key] = time.monotonic()
                        return
                    await _fetch_mapped_ref(path, source, dest, use_token, settings)
                    return
        except SourceError as exc:
            _LOG.warning("on-use refresh of %s %s failed: %s", repo, branch, exc.message)
        _BRANCH_RETRY_AT[key] = time.monotonic() + _BRANCH_RETRY_SECONDS


async def _known_default_branch(path: Path, settings: Settings) -> str | None:
    branch = _DEFAULT_BRANCHES.get(path)
    if branch is not None:
        return branch
    code, out, _ = await run_git(
        path, "symbolic-ref", "refs/remotes/origin/HEAD", settings=settings, max_output=2000,
    )
    prefix = "refs/remotes/origin/"
    if code == 0 and out.strip().startswith(prefix):
        branch = out.strip().removeprefix(prefix)
        _DEFAULT_BRANCHES[path] = branch
        return branch
    return None


async def _preferred_ref(path: Path, ref: str, settings: Settings) -> str:
    """Resolve a bare branch name to its remote-tracking ref.

    Background fetches only update refs/remotes/origin/*, so a local refs/heads/main
    (left by the initial clone or an old on-demand fetch) silently goes stale. Tags
    keep git's normal precedence; SHAs, HEAD and explicit ref paths are unchanged.
    """
    if (
        not ref
        or ref == "HEAD"
        or ref.startswith(("origin/", "refs/", "-"))
        or _COMMIT_SHA_RE.match(ref)
        or any(token in ref for token in _REF_EXPRESSION_CHARS)
    ):
        return ref
    remote = f"refs/remotes/origin/{ref}"
    if await _ref_exists(path, f"refs/tags/{ref}", settings):
        return ref
    if await _ref_exists(path, remote, settings):
        return remote
    if await _ref_exists(path, f"refs/heads/{ref}", settings):
        # Only a local copy exists (left by the old on-demand fetch path): aim at
        # the remote-tracking ref so it is fetched; rev_parse falls back to the
        # local branch if that fetch is impossible.
        return remote
    return ref


async def _ref_exists(path: Path, full_ref: str, settings: Settings) -> bool:
    code, _, _ = await run_git(
        path, "show-ref", "--verify", "--quiet", full_ref,
        settings=settings,
        max_output=200,
    )
    return code == 0


async def is_shallow_repo(path: Path, settings: Settings) -> bool:
    return _shallow_path(path).is_file()


async def _ref_not_found_message(
    path: Path,
    repo: str,
    ref: str,
    err: str,
    settings: Settings,
) -> str:
    message = f"ref not found in {repo}: {ref}"
    if err.strip():
        message += f"; {err.strip()}"
    if not await is_shallow_repo(path, settings):
        return message
    if _FULL_COMMIT_SHA_RE.match(ref):
        hint = "the commit was also not fetchable from origin"
    elif _COMMIT_SHA_RE.match(ref):
        hint = (
            "abbreviated commit SHAs cannot be fetched from origin; pass the full "
            "40-character SHA, or call refresh_repos with unshallow=true"
        )
    else:
        hint = (
            "pass a full commit SHA, or call refresh_repos with refs=[...], deepen or "
            "unshallow=true"
        )
    return (
        f"{message}; {repo} is a shallow clone, so commits that are not the tip of a "
        f"fetched branch or tag are not available locally; {hint}"
    )


async def search_source(
    *,
    repo: str,
    ref: str,
    pattern: str,
    glob: Optional[str],
    limit: int,
    settings: Settings,
    mode: str = "auto",
    case_sensitive: bool = False,
    context: int = 0,
    offset: int = 0,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
    include_matches: bool = False,
) -> dict[str, Any]:
    if mode not in SEARCH_MODES:
        raise SourceError("BAD_ARGUMENT", f"mode must be one of: {', '.join(SEARCH_MODES)}")
    if not 0 <= context <= _MAX_SEARCH_CONTEXT:
        raise SourceError("BAD_ARGUMENT", f"context must be between 0 and {_MAX_SEARCH_CONTEXT}")
    if offset < 0:
        raise SourceError("BAD_ARGUMENT", "offset must be >= 0")
    limit = max(1, min(limit, _MAX_SEARCH_LIMIT))
    path = await ensure_repo(repo, settings)
    resolved = await _resolve_ref(
        repo, ref, settings, deployment=deployment, environment=environment
    )
    tree = resolved["commit"]
    effective_pattern = pattern
    ignore_case = not case_sensitive
    if mode != "fixed" and pattern.startswith(_INLINE_CASE_FLAG):
        effective_pattern = pattern[len(_INLINE_CASE_FLAG):]
        ignore_case = True
    effective_mode, fallback = _select_search_mode(mode, effective_pattern)

    async def grep(
        grep_mode: str,
        *,
        grep_context: int = 0,
        paths: Optional[list[str]] = None,
    ) -> tuple[int, str, str]:
        args = _grep_args(
            pattern=effective_pattern,
            ref=tree,
            glob=None if paths else glob,
            mode=grep_mode,
            ignore_case=ignore_case,
            context=grep_context,
            paths=paths,
        )
        return await run_git(
            path,
            *args,
            settings=settings,
            max_output=_SEARCH_OUTPUT_CAP,
            allow_lazy_fetch=False,
        )

    async def execute_search() -> tuple[int, str, str]:
        nonlocal effective_mode, fallback
        result = await grep(effective_mode)
        code, _, err = result
        if code not in (0, 1) and mode == "auto" and effective_mode != "fixed":
            if _is_grep_pattern_error(err) or _is_pcre_unavailable(err):
                fallback = (
                    f"{effective_mode} pattern rejected by git grep "
                    f"({_first_line(err)}); searched as fixed string"
                )
                effective_mode = "fixed"
                result = await grep(effective_mode)
        return result

    key = (path, tree, effective_pattern, glob, mode, ignore_case)

    async def cached_search() -> _SearchResult:
        cached = _SEARCH_CACHE.get(key)
        if cached is not None:
            _SEARCH_CACHE.move_to_end(key)
            return cached
        code, out, err = await execute_search()
        if code == 1 and err:
            # git grep can report missing objects on stderr with exit code 1.
            code = 128
        if code not in (0, 1):
            if _is_missing_blob_error(err):
                raise SourceError(
                    "REPO_BLOBS_MISSING",
                    f"{repo} is missing blobs required to search {resolved['ref']}",
                )
            if _is_grep_pattern_error(err) or _is_pcre_unavailable(err):
                raise SourceError("BAD_PATTERN", f"{effective_mode} pattern rejected: {err.strip()}")
            raise SourceError("GIT_GREP_FAILED", err.strip())
        result = _index_grep(out if code == 0 else "", effective_mode, fallback)
        _remember_search(key, result)
        return result

    # Resolve the commit before sharing work. An exact-key lock also covers
    # narrow globs, which intentionally bypass the full-repo semaphore.
    lock_key = (asyncio.get_running_loop(), key)
    lock = _SEARCH_LOCKS.setdefault(lock_key, asyncio.Lock())
    async with lock:
        if _is_broad_glob(glob) and key not in _SEARCH_CACHE:
            async with _full_repo_search_semaphore(settings):
                result = await cached_search()
        else:
            result = await cached_search()

    effective_mode, fallback = result.mode, result.fallback
    output_truncated = result.truncated
    total = len(result.offsets)
    # Git emits matching lines in file/line order. At most 'context' extra
    # matches on either side can overlap the displayed context.
    start = max(0, offset - context)
    window = [
        _grep_record(result.output, pos, tree)
        for pos in result.offsets[start:offset + limit + context]
    ]
    page = window[offset - start:offset - start + limit]
    context_lines: dict[str, dict[int, str]] = {}
    match_lines: dict[str, set[int]] = {}
    for file, line, _ in window:
        match_lines.setdefault(file, set()).add(line)
    if context and page:
        wanted: dict[str, set[int]] = {}
        for file, line, _ in page:
            wanted.setdefault(file, set()).update(range(line - context, line + context + 1))
        ctx_code, ctx_out, _ = await grep(effective_mode, grep_context=context, paths=list(wanted))
        if ctx_code == 0:
            for pos in _grep_offsets(ctx_out):
                file, line, text = _grep_record(ctx_out, pos, tree)
                if file in wanted and line in wanted[file]:
                    context_lines.setdefault(file, {})[line] = text

    matches = [
        _match_entry(file, line, text, context, context_lines.get(file, {}))
        for file, line, text in page
    ]
    returned_end = offset + len(page)
    has_more = returned_end < total or output_truncated
    if not total and not output_truncated:
        output = (
            f"no matches for {effective_pattern!r} (mode={effective_mode}, "
            f"{'case-insensitive' if ignore_case else 'case-sensitive'})"
        )
    elif not page:
        output = f"no matches at offset {offset}; total_matches={total}"
    else:
        output = _render_matches(matches, match_lines)
        if has_more:
            output += f"\n\n... more matches; continue with offset={returned_end}"
    data: dict[str, Any] = {
        **resolved,
        "pattern": effective_pattern,
        "mode": effective_mode,
        "case_sensitive": not ignore_case,
        "context": context,
        "matched": total > 0,
        "total_matches": total,
        "total_exact": not output_truncated,
        "files_with_matches": result.file_count,
        "offset": offset,
        "limit": limit,
        "returned": len(page),
        "has_more": has_more,
        "next_offset": returned_end if has_more else None,
        "output": output,
    }
    if include_matches:
        data["matches"] = matches
    if output_truncated:
        data["total_note"] = (
            f"git grep output exceeded {_SEARCH_OUTPUT_CAP} characters; total_matches is a "
            "lower bound. Narrow the pattern or glob for an exact count."
        )
    if fallback:
        data["fallback"] = fallback
    return data


class _SearchResult(NamedTuple):
    output: str
    offsets: array
    file_count: int
    truncated: bool
    mode: str
    fallback: str | None


_SEARCH_LOCKS: weakref.WeakValueDictionary[tuple, asyncio.Lock] = weakref.WeakValueDictionary()
_SEARCH_CACHE: OrderedDict[tuple, _SearchResult] = OrderedDict()
_SEARCH_CACHE_SIZES: dict[tuple, int] = {}
_SEARCH_CACHE_SIZE = 0


def _remember_search(key: tuple, result: _SearchResult) -> None:
    global _SEARCH_CACHE_SIZE
    size = sum(sys.getsizeof(item) for item in (*key, *result, key, result))
    if size > _SEARCH_CACHE_BYTES:
        return
    _SEARCH_CACHE_SIZE -= _SEARCH_CACHE_SIZES.get(key, 0)
    _SEARCH_CACHE[key] = result
    _SEARCH_CACHE.move_to_end(key)
    _SEARCH_CACHE_SIZES[key] = size
    _SEARCH_CACHE_SIZE += size
    while len(_SEARCH_CACHE) > _SEARCH_CACHE_ENTRIES or _SEARCH_CACHE_SIZE > _SEARCH_CACHE_BYTES:
        oldest, _ = _SEARCH_CACHE.popitem(last=False)
        _SEARCH_CACHE_SIZE -= _SEARCH_CACHE_SIZES.pop(oldest)


def _is_broad_glob(glob: Optional[str]) -> bool:
    if not glob or glob.startswith(":"):
        return True
    while glob.startswith("./"):
        glob = glob[2:]
    root = glob.split("/", 1)[0]
    return root in ("", ".") or any(char in root for char in "*?[\\")


# Match at the current offset only. Paths can contain colons and newlines.
_GREP_ROW = re.compile(r"[^\0]+\0[0-9]+\0[^\n]*(?:\n|\Z)")


def _grep_offsets(out: str) -> Iterator[int]:
    truncated = out.endswith(_TRUNCATION_MARKER)
    end = len(out) - len(_TRUNCATION_MARKER) if truncated else len(out)
    pos = 0
    while pos < end:
        if out.startswith("--\n", pos):
            pos += 3
            continue
        row = _GREP_ROW.match(out, pos, end)
        if row is None or (truncated and row.end() == end and out[end - 1] != "\n"):
            break
        yield pos
        pos = row.end()


def _index_grep(out: str, mode: str, fallback: str | None) -> _SearchResult:
    # Store four bytes per hit instead of retaining a Python record per line.
    offsets = array("I")
    files = set()
    for pos in _grep_offsets(out):
        offsets.append(pos)
        files.add(out[pos:out.index("\0", pos)])
    return _SearchResult(out, offsets, len(files), out.endswith(_TRUNCATION_MARKER), mode, fallback)


def _grep_record(out: str, pos: int, tree: str) -> tuple[str, int, str]:
    path_end = out.index("\0", pos)
    line_end = out.index("\0", path_end + 1)
    text_end = out.find("\n", line_end + 1)
    if text_end < 0:
        text_end = len(out)
    # One extra character preserves the public text_truncated flag.
    text = out[line_end + 1:min(text_end, line_end + 2 + _MAX_MATCH_TEXT)]
    return out[pos:path_end].removeprefix(f"{tree}:"), int(out[path_end + 1:line_end]), text


def _clip_text(text: str) -> tuple[str, bool]:
    if len(text) <= _MAX_MATCH_TEXT:
        return text, False
    return text[:_MAX_MATCH_TEXT], True


def _match_entry(
    file: str,
    line: int,
    text: str,
    context: int,
    lines: dict[int, str],
) -> dict[str, Any]:
    clipped, cut = _clip_text(text)
    entry: dict[str, Any] = {"file": file, "line": line, "text": clipped}
    if cut:
        entry["text_truncated"] = True
    if context:
        entry["context_before"] = [
            {"line": number, "text": _clip_text(lines[number])[0]}
            for number in range(max(1, line - context), line)
            if number in lines
        ]
        entry["context_after"] = [
            {"line": number, "text": _clip_text(lines[number])[0]}
            for number in range(line + 1, line + context + 1)
            if number in lines
        ]
    return entry


def _render_matches(matches: list[dict[str, Any]], match_lines: dict[str, set[int]]) -> str:
    out: list[str] = []
    current_file: Optional[str] = None
    last_line: Optional[int] = None
    for match in matches:
        file = match["file"]
        if file != current_file:
            if out:
                out.append("")
            out.append(file)
            current_file = file
            last_line = None
        block = [
            *match.get("context_before", []),
            {"line": match["line"], "text": match["text"]},
            *match.get("context_after", []),
        ]
        for item in block:
            number = item["line"]
            if last_line is not None and number <= last_line:
                continue
            if last_line is not None and number > last_line + 1:
                out.append("--")
            separator = ":" if number in match_lines.get(file, set()) else "-"
            out.append(f"{number}{separator}{item['text']}")
            last_line = number
    return "\n".join(out)


async def read_source(
    *,
    repo: str,
    ref: str,
    filepath: str,
    settings: Settings,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
    max_chars: Optional[int] = None,
) -> dict[str, Any]:
    _reject_bad_filepath(filepath)
    if max_chars is not None and not 1 <= max_chars <= _MAX_READ_BYTES:
        raise SourceError("BAD_ARGUMENT", f"max_chars must be between 1 and {_MAX_READ_BYTES}")
    max_chars = _MAX_READ_BYTES if max_chars is None else max_chars
    if start_line is not None and start_line < 1:
        raise SourceError("BAD_ARGUMENT", "start_line must be >= 1")
    if end_line is not None and end_line < 1:
        raise SourceError("BAD_ARGUMENT", "end_line must be >= 1")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise SourceError("BAD_ARGUMENT", "end_line must be >= start_line")
    path = await ensure_repo(repo, settings)
    resolved = await _resolve_ref(
        repo, ref, settings, deployment=deployment, environment=environment
    )
    code, out, err = await run_git(
        path, "show", f"{resolved['commit']}:{filepath}",
        settings=settings,
        max_output=settings.read_max_file_bytes,
    )
    if code != 0:
        if code == 128 and ("does not exist in" in err or "exists on disk, but not in" in err):
            raise SourceError("PATH_NOT_FOUND", f"{filepath} does not exist in {repo} at {resolved['ref']}")
        raise SourceError("GIT_SHOW_FAILED", err.strip())
    file_truncated = out.endswith(_TRUNCATION_MARKER)
    out = out.removesuffix(_TRUNCATION_MARKER)
    lines = out.splitlines(keepends=True)
    first = start_line or 1
    last = min(end_line or len(lines), len(lines))
    selected: list[str] = []
    size = 0
    line_cut = False
    for line in lines[first - 1:last]:
        if selected and size + len(line) > max_chars:
            break
        line_cut = len(line) > max_chars
        selected.append(line[:max_chars])
        size += len(selected[-1])
    returned_end = first + len(selected) - 1
    file_limit_reached = file_truncated and (end_line is None or end_line >= len(lines))
    truncated = returned_end < last or line_cut or file_limit_reached
    data: dict[str, Any] = {
        **resolved,
        "filepath": filepath,
        "total_lines": len(lines),
        "start_line": first,
        "end_line": returned_end,
        "truncated": truncated,
        "content": "".join(selected),
    }
    if returned_end < last or line_cut:
        data["hint"] = (
            f"output limited to {max_chars} characters; continue with "
            f"start_line={returned_end + 1}"
        )
    elif file_limit_reached:
        data["hint"] = "file exceeded the repository read limit"
    if file_truncated:
        data["total_lines_exact"] = False
    return data


async def source_log(
    *,
    repo: str,
    ref: str,
    filepath: Optional[str],
    n: int,
    settings: Settings,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
) -> dict[str, Any]:
    path = await ensure_repo(repo, settings)
    resolved = await _resolve_ref(
        repo, ref, settings, deployment=deployment, environment=environment
    )
    args = ["log", resolved["commit"], f"-{max(1, min(n, 100))}", "--oneline", "--decorate"]
    if filepath:
        _reject_bad_filepath(filepath)
        args.extend(["--", filepath])
    code, out, err = await run_git(path, *args, settings=settings, max_output=60_000)
    if code != 0:
        raise SourceError("GIT_LOG_FAILED", err.strip())
    data = {**resolved, "output": out, "shallow": await is_shallow_repo(path, settings)}
    if data["shallow"] and len(out.splitlines()) < n:
        data["warning"] = (
            "history is truncated because the repository is a shallow clone; "
            "call refresh_repos with deepen or unshallow=true for older commits"
        )
        if settings.is_full_history_repo(repo):
            data["warning"] += (
                "; this repo is configured for full history, so the background refresh "
                "will unshallow it"
            )
    return data


async def source_diff(
    *,
    repo: str,
    ref1: str,
    ref2: str,
    filepath: Optional[str],
    settings: Settings,
    mode: Optional[str] = None,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
    exclude_lockfiles: bool = True,
) -> dict[str, Any]:
    mode = mode or ("patch" if filepath else "stat")
    if mode not in DIFF_MODES:
        raise SourceError("BAD_ARGUMENT", f"mode must be one of: {', '.join(DIFF_MODES)}")
    if filepath:
        _reject_bad_filepath(filepath)
    path = await ensure_repo(repo, settings)
    resolved1 = await _resolve_ref(
        repo, ref1, settings, deployment=deployment, environment=environment
    )
    resolved2 = await _resolve_ref(
        repo, ref2, settings, deployment=deployment, environment=environment
    )
    args = ["diff", resolved1["commit"], resolved2["commit"]]
    if mode == "stat":
        args.append("--stat=200")
    elif mode == "name-status":
        args.append("--name-status")
    if filepath or exclude_lockfiles:
        args.append("--")
        if filepath:
            args.append(filepath)
        if exclude_lockfiles:
            args.extend(_LOCKFILE_PATHSPECS)
    code, out, err = await run_git(path, *args, settings=settings, max_output=80_000)
    if code != 0:
        raise SourceError("GIT_DIFF_FAILED", err.strip())
    data: dict[str, Any] = {
        "repo": repo,
        "ref1": resolved1["ref"],
        "commit1": resolved1["commit"],
        "ref2": resolved2["ref"],
        "commit2": resolved2["commit"],
        "mode": mode,
        "truncated": out.endswith(_TRUNCATION_MARKER),
        "output": out or "no diff",
    }
    runtime_sides = {
        side: resolved
        for side, resolved in (("ref1", resolved1), ("ref2", resolved2))
        if resolved.get("source") != "explicit"
    }
    if runtime_sides:
        data["runtime"] = runtime_sides
    return data


async def list_repo_tags(
    repo: str,
    limit: int,
    settings: Settings,
    pattern: Optional[str] = None,
) -> dict[str, Any]:
    if pattern is not None and (pattern.startswith("-") or len(pattern) > 200):
        raise SourceError("BAD_ARGUMENT", f"bad tag pattern: {pattern!r}")
    path = await ensure_repo(repo, settings)
    args = ["tag", "-l"]
    if pattern:
        args.append(pattern)
    code, out, err = await run_git(path, *args, settings=settings, max_output=2_000_000)
    if code != 0:
        raise SourceError("GIT_TAGS_FAILED", err.strip())
    tags = [
        line.strip()
        for line in out.removesuffix(_TRUNCATION_MARKER).splitlines()
        if line.strip()
    ]
    version_tags = sorted(
        (tag for tag in tags if _version_sort_key(tag) is not None),
        key=lambda tag: _version_sort_key(tag) or (),
        reverse=True,
    )
    other_tags = sorted(tag for tag in tags if _version_sort_key(tag) is None)
    ordered = version_tags + other_tags
    return {
        "repo": repo,
        "pattern": pattern,
        "tags": ordered[: max(1, min(limit, _MAX_TAG_LIMIT))],
        "total": len(tags),
        "version_tags": len(version_tags),
        "non_version_tags": len(other_tags),
        "order": (
            "version tags newest first (a component prefix such as 'dify-' or 'backend/' "
            "and a v prefix are allowed), then other tags by name"
        ),
    }


def _version_sort_key(tag: str) -> Optional[tuple[Any, ...]]:
    match = _VERSION_TAG_RE.match(tag)
    if not match:
        return None
    numbers = [int(part) for part in match.group(2).split(".")]
    numbers += [0] * (4 - len(numbers))
    suffix = match.group(3) or ""
    prefix = match.group("prefix") or ""
    if not suffix:
        rank = 1
    elif _PRERELEASE_RE.match(suffix):
        rank = 0  # 1.2.3-rc1 sorts before 1.2.3
    else:
        rank = 2  # 1.2.3-fix.4 / hotfix builds sort after 1.2.3
    # Same version: the bare tag first, then prefixed ones (sorted descending overall).
    return (*numbers, rank, 0 if prefix else 1, _natural_key(suffix), _natural_key(prefix))


def _natural_key(text: str) -> tuple[tuple[int, int, str], ...]:
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part.lower())
        for part in re.findall(r"\d+|\D+", text)
    )


async def source_tree(
    *,
    repo: str,
    ref: str,
    path: Optional[str],
    settings: Settings,
    recursive: bool = False,
    limit: int = _DEFAULT_TREE_LIMIT,
    offset: int = 0,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
) -> dict[str, Any]:
    tree_path = normalize_repo_path(path)
    if tree_path:
        _reject_bad_filepath(tree_path)
    if offset < 0:
        raise SourceError("BAD_ARGUMENT", "offset must be >= 0")
    limit = max(1, min(limit, _MAX_TREE_LIMIT))
    repo_dir = await ensure_repo(repo, settings)
    resolved = await _resolve_ref(
        repo, ref, settings, deployment=deployment, environment=environment
    )
    commit = resolved["commit"]
    object_type = "tree"
    if tree_path:
        code, out, _ = await run_git(
            repo_dir, "cat-file", "-t", f"{commit}:{tree_path}",
            settings=settings,
            max_output=2000,
        )
        if code != 0:
            raise SourceError(
                "PATH_NOT_FOUND", f"{tree_path} does not exist in {repo} at {resolved['ref']}"
            )
        object_type = out.strip()
    if object_type == "tree":
        args = ["ls-tree", "-z", "--long"]
        if recursive:
            args.extend(["-r", "-t"])
        args.append(f"{commit}:{tree_path}" if tree_path else commit)
        entry_prefix = f"{tree_path}/" if tree_path else ""
    else:
        args = ["ls-tree", "-z", "--long", commit, "--", tree_path]
        entry_prefix = ""
    code, out, err = await run_git(repo_dir, *args, settings=settings, max_output=_TREE_OUTPUT_CAP)
    if code != 0:
        raise SourceError("GIT_LS_TREE_FAILED", err.strip())
    truncated = out.endswith(_TRUNCATION_MARKER)
    records = out.removesuffix(_TRUNCATION_MARKER).split("\0")
    if truncated and records:
        records = records[:-1]
    entries: list[dict[str, Any]] = []
    for record in records:
        header, tab, name = record.partition("\t")
        fields = header.split()
        if not tab or len(fields) != 4:
            continue
        mode, entry_type, _, size = fields
        entry: dict[str, Any] = {"path": entry_prefix + name, "type": entry_type, "mode": mode}
        if size.isdigit():
            entry["size"] = int(size)
        entries.append(entry)
    total = len(entries)
    page = entries[offset:offset + limit]
    returned_end = offset + len(page)
    has_more = returned_end < total or truncated
    return {
        **resolved,
        "path": tree_path,
        "object_type": object_type,
        "recursive": recursive,
        "entries": page,
        "total": total,
        "total_exact": not truncated,
        "offset": offset,
        "limit": limit,
        "returned": len(page),
        "has_more": has_more,
        "next_offset": returned_end if has_more else None,
    }


def normalize_repo_path(path: Optional[str]) -> str:
    value = (path or "").strip()
    while value.startswith("./"):
        value = value[2:]
    if value in ("", "."):
        return ""
    if value.startswith("/"):
        raise SourceError("BAD_FILEPATH", f"bad filepath: {path}")
    return value.rstrip("/")


async def _resolve_ref(
    repo: str,
    ref: str,
    settings: Settings,
    *,
    deployment: Optional[str] = None,
    environment: Optional[str] = None,
) -> dict[str, Any]:
    if not ref or ref == "runtime":
        from .runtime import resolve_runtime_ref

        return await resolve_runtime_ref(
            repo=repo,
            deployment=deployment,
            settings=settings,
            environment=environment,
        )
    commit = await rev_parse(repo, ref, settings)
    return {"repo": repo, "ref": ref, "commit": commit, "source": "explicit"}


def _remote_ref_names(ref: str) -> tuple[str, str]:
    branch = f"refs/heads/{ref.removeprefix('origin/')}"
    tag = f"refs/tags/{ref}"
    return (tag, branch) if _TAG_LIKE_RE.match(ref) else (branch, tag)


async def _lookup_remote_refs(
    path: Path, patterns: list[str], settings: Settings
) -> tuple[dict[str, str], bool]:
    args = ("ls-remote", "--exit-code", "origin", *patterns)
    timeout = min(settings.git_timeout_seconds, 20.0)
    max_output = max(8000, 2 * sum(len(pattern) + 80 for pattern in patterns))
    use_token = True
    code, out, err = await run_git(path, *args, settings=settings, max_output=max_output, timeout_seconds=timeout)
    if code not in (0, 2) and settings.github_token and _is_git_auth_failure(err):
        use_token = False
        code, out, err = await run_git(
            path, *args, settings=settings, max_output=max_output, timeout_seconds=timeout,
            use_github_token=False,
        )
    if code == 2:
        return {}, use_token
    if code != 0 or out.endswith(_TRUNCATION_MARKER):
        raise SourceError("GIT_FETCH_FAILED", err.strip() or "git ls-remote failed or returned too many refs")
    advertised = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name and not name.endswith("^{}"):
            advertised[name] = sha
    if not advertised:
        raise SourceError("GIT_FETCH_FAILED", "git ls-remote returned no usable ref")
    return advertised, use_token


async def _fetch_ref(path: Path, ref: str, settings: Settings) -> bool:
    advertised, use_token = await _lookup_remote_refs(path, list(_remote_ref_names(ref)), settings)
    return await _fetch_advertised_ref(path, ref, advertised, use_token, settings)


async def _fetch_advertised_ref(
    path: Path, ref: str, advertised: dict[str, str], use_token: bool, settings: Settings
) -> bool:
    source = next((name for name in _remote_ref_names(ref) if name in advertised), None)
    if source is None:
        return False
    dest = source.replace("refs/heads/", "refs/remotes/origin/", 1) if source.startswith("refs/heads/") else source
    await _fetch_mapped_ref(path, source, dest, use_token, settings)
    return True


async def _fetch_mapped_ref(
    path: Path, source: str, dest: str, use_token: bool, settings: Settings
) -> None:
    code, _, err = await run_git(
        path, "fetch", *await _shallow_fetch_args(path, settings), "--no-tags", "--force",
        "origin", f"+{source}:{dest}", settings=settings, max_output=8000, use_github_token=use_token,
    )
    if code != 0:
        raise SourceError("GIT_FETCH_FAILED", err.strip() or f"git fetch exited {code}")
    if branch := _tracking_branch(dest):
        key = (str(path), branch)
        _BRANCH_FETCHED_AT[key] = time.monotonic()
        _BRANCH_RETRY_AT.pop(key, None)


async def _fetch_commit(path: Path, sha: str, settings: Settings) -> bool:
    sha = sha.lower()
    args = (
        "fetch",
        *await _shallow_fetch_args(path, settings),
        "--no-tags",
        "origin",
        f"+{sha}:refs/source-mcp/commits/{sha}",
    )
    code, _, err = await run_git(path, *args, settings=settings, max_output=8000)
    if code != 0 and settings.github_token and _is_git_auth_failure(err):
        code, _, err = await run_git(
            path, *args,
            settings=settings,
            max_output=8000,
            use_github_token=False,
        )
    if code == 0:
        return True
    if _is_missing_remote_commit(err):
        return False
    raise SourceError("GIT_FETCH_FAILED", err.strip() or f"git fetch exited {code}")


async def _shallow_fetch_args(path: Path, settings: Settings) -> tuple[str, ...]:
    # Keep shallow clones shallow, but never re-truncate a repo that already has history.
    return ("--depth=1",) if await is_shallow_repo(path, settings) else ()


async def _ensure_ref_present(
    path: Path,
    repo: str,
    ref: str,
    settings: Settings,
) -> dict[str, Any]:
    # Branches live under refs/remotes/origin/*, which git does not find from a
    # short name; resolve the same way rev_parse does.
    target = await _preferred_ref(path, ref, settings)
    code, out, _ = await run_git(
        path, "rev-parse", "--verify", "-q", f"{target}^{{commit}}",
        settings=settings,
        max_output=2000,
    )
    is_sha = bool(_COMMIT_SHA_RE.match(ref))
    if code == 0 and is_sha:
        return {"ref": ref, "status": "present", "commit": out.strip()}
    if code == 0:
        # Branch or tag names may have moved; refresh them from origin.
        status = "refreshed" if await _fetch_ref(path, ref, settings) else "local-only"
    elif _FULL_COMMIT_SHA_RE.match(ref):
        status = "fetched" if await _fetch_commit(path, ref, settings) else "not_found"
    elif is_sha and await is_shallow_repo(path, settings):
        return {
            "ref": ref,
            "status": "not_found",
            "error": (
                "abbreviated commit SHAs cannot be fetched from origin; pass the full "
                "40-character SHA or use unshallow=true"
            ),
        }
    else:
        status = "fetched" if await _fetch_ref(path, ref, settings) else "not_found"
    target = await _preferred_ref(path, ref, settings)
    code, out, _ = await run_git(
        path, "rev-parse", "--verify", "-q", f"{target}^{{commit}}",
        settings=settings,
        max_output=2000,
    )
    if code != 0:
        return {"ref": ref, "status": "not_found"}
    return {"ref": ref, "status": status, "commit": out.strip()}


async def _repo_snapshot(path: Path, settings: Settings) -> dict[str, Any]:
    code, out, err = await run_git(
        path, "for-each-ref", "--format=%(objectname) %(refname)",
        settings=settings,
        max_output=20_000_000,
    )
    if code != 0:
        raise SourceError("GIT_REFS_FAILED", err.strip())
    refs: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2:
            refs[parts[1]] = parts[0]
    return {"refs": refs, "shallow_boundary": await _shallow_boundary(path, settings)}


async def _shallow_boundary(path: Path, settings: Settings) -> frozenset[str]:
    try:
        return frozenset(line.strip() for line in _shallow_path(path).read_text().splitlines() if line.strip())
    except OSError:
        return frozenset()


def _snapshot_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old_refs: dict[str, str] = before["refs"]
    new_refs: dict[str, str] = after["refs"]
    added = sorted(set(new_refs) - set(old_refs))
    removed = sorted(set(old_refs) - set(new_refs))
    updated = sorted(ref for ref in set(old_refs) & set(new_refs) if old_refs[ref] != new_refs[ref])
    history_changed = before["shallow_boundary"] != after["shallow_boundary"]
    return {
        "total": len(added) + len(removed) + len(updated) + int(history_changed),
        "added_refs": len(added),
        "updated_refs": len(updated),
        "removed_refs": len(removed),
        "history_changed": history_changed,
        "sample": [
            *(f"+ {ref}" for ref in added),
            *(f"~ {ref}" for ref in updated),
            *(f"- {ref}" for ref in removed),
        ][:_MAX_CHANGED_REF_SAMPLE],
    }


async def _clone_repo(path: Path, repo: str, settings: Settings) -> None:
    url = _repo_url(repo, settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    # Repos configured for full history get a complete clone; others stay shallow.
    depth_args = () if settings.is_full_history_repo(repo) else ("--depth=1",)
    # Like later fetches, take only the remote default branch (plus tags); a
    # full-history clone would otherwise download every branch.
    branch_args = () if settings.fetch_all_branches else ("--single-branch",)
    code, _, err = await run_git(
        path.parent, "clone", *depth_args, *branch_args, url, str(path),
        settings=settings,
        max_output=8000,
        timeout_seconds=settings.git_history_timeout_seconds,
    )
    if code != 0:
        if not existed and path.exists():
            # Do not leave a half-written clone that later looks like a valid repo.
            shutil.rmtree(path, ignore_errors=True)
        raise SourceError("GIT_CLONE_FAILED", f"{repo}: {err.strip()}")
    # Cache the default branch and settle the refspec now, so repo_status does
    # not report the fresh clone as stale or mis-configured until the next cycle.
    with suppress(SourceError):
        await _configure_origin(path, repo, settings)
    # --single-branch only follows tags reachable from that branch; release tags
    # cut on other branches would otherwise wait for the next background fetch.
    code, _, err = await run_git(
        path, "fetch", "--prune", "--tags", "--force", "origin",
        settings=settings,
        max_output=8000,
        timeout_seconds=settings.git_history_timeout_seconds,
    )
    if code == 0:
        _mark_full_fetch(path)
    else:
        _LOG.warning("tag fetch after cloning %s failed: %s", repo, err.strip())


ALL_BRANCHES_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"
_DEFAULT_BRANCH_CONFIG = "source-mcp.defaultbranch"


async def _configure_origin(path: Path, repo: str, settings: Settings) -> bool:
    """Point origin at the repo URL and set the fetch refspec.

    By default only the remote default branch is fetched (tags come with --tags,
    other branches on demand). Returns True when the refspec had to be changed,
    e.g. a `clone --depth=1`/--single-branch made on a hotfix branch, which made
    `fetch --all` "succeed" while origin/main never moved.
    """
    await _configure_origin_url(path, repo, settings)
    branch = None if settings.fetch_all_branches else await _remote_default_branch(path, settings)
    wanted = _desired_fetch_refspec(branch, settings)
    if wanted is None or await fetch_refspecs(path, settings) == [wanted]:
        return False
    code, _, err = await run_git(
        path, "config", "--replace-all", "remote.origin.fetch", wanted,
        settings=settings, max_output=4000,
    )
    if code != 0:
        raise SourceError("GIT_REMOTE_FAILED", f"{repo}: cannot set fetch refspec: {err.strip()}")
    _LOG.warning("set fetch refspec of %s to %s", repo, wanted)
    return True


async def _configure_origin_url(path: Path, repo: str, settings: Settings) -> None:
    url = _repo_url(repo, settings)
    code, out, _ = await run_git(
        path, "remote", "get-url", "origin", settings=settings, max_output=2000,
    )
    if code == 0 and out.strip() == url:
        return
    args = ("remote", "set-url", "origin", url) if code == 0 else ("remote", "add", "origin", url)
    code, _, err = await run_git(path, *args, settings=settings, max_output=4000)
    if code != 0:
        raise SourceError("GIT_REMOTE_FAILED", f"{repo}: {err.strip()}")


def _desired_fetch_refspec(branch: str | None, settings: Settings) -> str | None:
    if settings.fetch_all_branches:
        return ALL_BRANCHES_REFSPEC
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}" if branch else None


async def _remote_default_branch(path: Path, settings: Settings) -> Optional[str]:
    """Remote HEAD branch, asked once and cached in the clone's git config."""
    code, out, _ = await run_git(
        path, "config", "--get", _DEFAULT_BRANCH_CONFIG, settings=settings, max_output=500
    )
    if code == 0 and out.strip():
        _DEFAULT_BRANCHES[path] = out.strip()
        return out.strip()
    code, out, _ = await run_git(
        path, "ls-remote", "--symref", "origin", "HEAD",
        settings=settings,
        max_output=4000,
        timeout_seconds=min(settings.git_timeout_seconds, 20.0),
    )
    branch = None
    for line in out.splitlines() if code == 0 else []:
        if line.startswith("ref: refs/heads/") and line.rstrip().endswith("HEAD"):
            branch = line.split(None, 2)[1].removeprefix("refs/heads/")
            break
    if not branch:
        return None
    await run_git(path, "config", _DEFAULT_BRANCH_CONFIG, branch, settings=settings, max_output=500)
    # Keep origin/HEAD (used as default_branch_ref) pointing at the real default.
    await run_git(
        path, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}",
        settings=settings,
        max_output=500,
    )
    _DEFAULT_BRANCHES[path] = branch
    return branch


async def fetch_refspecs(path: Path, settings: Settings) -> list[str]:
    code, out, _ = await run_git(
        path, "config", "--get-all", "remote.origin.fetch",
        settings=settings,
        max_output=4000,
    )
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


async def _can_auto_fetch(path: Path, repo: str, settings: Settings) -> bool:
    if settings.github_token or repo in settings.repo_urls:
        return True
    code, out, _ = await run_git(
        path, "remote", "get-url", "origin",
        settings=settings,
        max_output=2000,
    )
    return code == 0 and bool(out.strip())


def _repo_url(repo: str, settings: Settings) -> str:
    url = settings.repo_urls.get(repo) or f"https://github.com/langgenius/{repo}.git"
    return _with_github_token(url, settings)


def _with_github_token(url: str, settings: Settings) -> str:
    m = _SSH_URL_RE.match(url)
    if m:
        return f"https://github.com/{m.group(1)}"
    return url


def _git_env(
    settings: Settings,
    *,
    use_github_token: bool = True,
    allow_lazy_fetch: bool = True,
) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("SOURCE_MCP_GITHUB_TOKEN", None)
    env.pop("GIT_ASKPASS", None)
    if not allow_lazy_fetch:
        env["GIT_NO_LAZY_FETCH"] = "1"
    if settings.github_token and use_github_token:
        env["SOURCE_MCP_GITHUB_TOKEN"] = settings.github_token
        askpass = Path(__file__).resolve().parents[2] / "scripts" / "github_askpass.sh"
        env["GIT_ASKPASS"] = str(askpass)
    elif not use_github_token:
        env.setdefault("HOME", str(Path.home()))
    return env


def _iso(timestamp: Optional[float]) -> Optional[str]:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def background_refresh_status(repo: str, settings: Settings) -> dict[str, Any]:
    state = dict(_BACKGROUND_STATE.get(repo, {}))
    return {
        "enabled": settings.background_refresh_seconds > 0,
        "interval_seconds": settings.background_refresh_seconds,
        "last_attempt_at": _iso(state.get("last_attempt_at")),
        "last_success_at": _iso(state.get("last_success_at")),
        "last_actions": state.get("last_actions", []),
        "last_error": state.get("last_error"),
        "last_error_at": _iso(state.get("last_error_at")),
    }


async def background_refresh_repo(repo: str, settings: Settings) -> dict[str, Any]:
    """Fetch one repo for the background loop; errors are recorded, never raised."""
    state = _BACKGROUND_STATE.setdefault(repo, {})
    state["last_attempt_at"] = time.time()
    actions: list[str] = []
    errors: list[str] = []
    try:
        path = repo_path(settings, repo)
        async with _repo_lock(repo):
            if not is_git_repo(path):
                await _clone_repo(path, repo, settings)
                actions.append("cloned")
            elif not await _can_auto_fetch(path, repo, settings):
                actions.append("local-only")
            else:
                if await _configure_origin(path, repo, settings):
                    actions.append("refspec-repaired")
                last_fetch = _full_fetch_mtime(path)
                if (
                    "refspec-repaired" not in actions
                    and last_fetch is not None
                    and time.time() - last_fetch < settings.fetch_ttl_seconds
                ):
                    actions.append("fresh")
                else:
                    code, _, err = await run_git(
                        path, "fetch", "--all", "--prune", "--tags", "--force",
                        settings=settings,
                        max_output=8000,
                        timeout_seconds=settings.git_history_timeout_seconds,
                    )
                    if code == 0:
                        _mark_full_fetch(path)
                        actions.append("fetched")
                    else:
                        errors.append(f"fetch failed: {err.strip() or f'git exited {code}'}")
                if settings.is_full_history_repo(repo) and await is_shallow_repo(path, settings):
                    code, _, err = await run_git(
                        path, "fetch", "--all", "--prune", "--tags", "--force", "--unshallow",
                        settings=settings,
                        max_output=8000,
                        timeout_seconds=settings.git_history_timeout_seconds,
                    )
                    if code == 0:
                        _mark_full_fetch(path)
                        actions.append("unshallowed")
                    else:
                        errors.append(f"unshallow failed: {err.strip() or f'git exited {code}'}")
    except Exception as e:  # noqa: BLE001 - one repo must not stop the loop.
        errors.append(e.message if isinstance(e, SourceError) else str(e))
    now = time.time()
    state["last_actions"] = actions
    if errors:
        state["last_error"] = "; ".join(errors)
        state["last_error_at"] = now
        _LOG.warning("background refresh of %s failed: %s", repo, state["last_error"])
    else:
        state["last_error"] = None
        state["last_success_at"] = now
    return {"repo": repo, "actions": actions, "error": state["last_error"]}


async def background_refresh_all(settings: Settings) -> list[dict[str, Any]]:
    _BACKGROUND_RUN["last_run_started_at"] = time.time()
    async def refresh(repo: str) -> dict[str, Any]:
        return await background_refresh_repo(repo, settings)

    results = await _run_repo_tasks(settings.repo_names, refresh)
    _BACKGROUND_RUN["last_run_finished_at"] = time.time()
    return results


async def background_refresh_loop(
    settings: Settings,
    *,
    initial_delay: Optional[float] = None,
) -> None:
    interval = settings.background_refresh_seconds
    if interval <= 0:
        return
    delay = min(60.0, float(interval)) if initial_delay is None else initial_delay
    while True:
        await asyncio.sleep(delay)
        try:
            await background_refresh_all(settings)
        except Exception:  # noqa: BLE001 - keep the loop alive.
            _LOG.exception("background refresh run failed")
        delay = float(interval)


_FULL_FETCH_MARKER = "source-mcp-full-fetch"


def _git_dir(path: Path) -> Path:
    git_dir = path / ".git"
    if git_dir.is_dir():
        return git_dir
    if git_dir.is_file():
        with suppress(OSError):
            pointer = git_dir.read_text().strip()
            if pointer.startswith("gitdir: "):
                return path / pointer.removeprefix("gitdir: ")
    return path


def _shallow_path(path: Path) -> Path:
    git_dir = _git_dir(path)
    with suppress(OSError):
        git_dir = git_dir / (git_dir / "commondir").read_text().strip()
    return git_dir / "shallow"


def _mark_full_fetch(path: Path) -> None:
    """Record a successful `fetch --all`. FETCH_HEAD is also rewritten by the
    single-ref fetches done on demand, so its mtime cannot tell whether the
    branches were refreshed."""
    with suppress(OSError):
        (_git_dir(path) / _FULL_FETCH_MARKER).touch()


def _full_fetch_mtime(path: Path) -> Optional[float]:
    marker = _git_dir(path) / _FULL_FETCH_MARKER
    try:
        return marker.stat().st_mtime
    except OSError:
        return None


def _fetch_head_mtime(path: Path) -> Optional[float]:
    for candidate in (path / "FETCH_HEAD", path / ".git" / "FETCH_HEAD"):
        if candidate.exists():
            return candidate.stat().st_mtime
    return None


def _select_search_mode(mode: str, pattern: str) -> tuple[str, Optional[str]]:
    if mode != "auto":
        return mode, None
    if len(pattern) > 120:
        return "fixed", "pattern longer than 120 characters; searched as fixed string"
    # Extended regex is the default so alternation like "foo|bar" works; Perl-only
    # syntax (lookaround, \d, lazy quantifiers, inline groups) switches to PCRE.
    if _PERL_ONLY_RE_PATTERN.search(pattern):
        return "perl", None
    return "regex", None


def _is_pcre_unavailable(stderr: str) -> bool:
    lower = stderr.lower()
    return any(marker in lower for marker in _PCRE_UNAVAILABLE_MARKERS)


def _is_missing_remote_commit(stderr: str) -> bool:
    lower = stderr.lower()
    return any(marker in lower for marker in _MISSING_REMOTE_COMMIT_MARKERS)


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _is_grep_pattern_error(stderr: str) -> bool:
    lower = stderr.lower()
    return any(marker in lower for marker in _GREP_PATTERN_ERROR_MARKERS)


def _is_missing_blob_error(stderr: str) -> bool:
    lower = stderr.lower()
    return any(marker in lower for marker in _MISSING_BLOB_ERROR_MARKERS)


def _is_git_auth_failure(stderr: str) -> bool:
    lower = stderr.lower()
    return any(
        marker in lower
        for marker in (
            "authentication failed",
            "write access to repository not granted",
            "requested url returned error: 401",
            "requested url returned error: 403",
        )
    )


def _grep_args(
    *,
    pattern: str,
    ref: str,
    glob: Optional[str],
    mode: str,
    ignore_case: bool = True,
    context: int = 0,
    paths: Optional[list[str]] = None,
) -> list[str]:
    mode_flag = {"fixed": "-F", "regex": "-E", "perl": "-P"}[mode]
    # -z separates path, line number and text with NUL so paths containing ':' parse safely;
    # -I skips binary files, which otherwise print "Binary file ... matches".
    args = ["grep", "--threads=2", "-n", "-z", "-I", mode_flag]
    if ignore_case:
        args.append("-i")
    if context:
        args.append(f"-C{context}")
    args.extend(["-e", pattern, ref])
    if paths:
        args.extend(["--", *(f":(literal){item}" for item in paths)])
    elif glob:
        args.extend(["--", glob])
    return args


def _reject_bad_ref(ref: str) -> None:
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-") or ".." in ref:
        raise SourceError("BAD_ARGUMENT", f"bad ref: {ref!r}")


def _reject_bad_filepath(filepath: str) -> None:
    if filepath.startswith("/") or ".." in Path(filepath).parts:
        raise SourceError("BAD_FILEPATH", f"bad filepath: {filepath}")

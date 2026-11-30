"""Write tools: fork, create repository, create/delete branch, commit, open PR/issue, comment.

Every write goes through the same gates, in this order, before any HTTP request:

1. ``app.py`` only lists/allows these tools for the write API key and when
   ``settings.write_active`` is true (``handle`` re-checks ``write_active``).
2. Argument validation.
3. Repository allowlists: code (repos, branches, commits, fork targets) only ever
   lands under ``GITHUB_MCP_WRITE_OWNERS``; issues, PRs and comments may also target
   repos listed in ``GITHUB_MCP_UPSTREAM_REPOS``. With ``GITHUB_MCP_PR_FROM_OWN_FORK``
   on, a PR (only a PR) may target any repository when its head is ``owner:branch``
   and that owner is in ``GITHUB_MCP_WRITE_OWNERS``.
4. A per-process hourly write budget (``GITHUB_MCP_WRITE_RATE_PER_HOUR``).

Requests use the write token only and never fall back to the read token. No tool
deletes repositories, and commits never force-push. ``github_delete_branch`` is the
only deletion: own repositories only, never the default branch, and by default only
a branch whose current head was merged through a pull request.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import re
import time
from collections import deque
from typing import Any, Awaitable, Callable

import httpx

from . import github_http
from .mcp import (
    failure,
    optional_bool,
    optional_str,
    required_int,
    required_str,
    success,
)

# Test hook: unit tests install an ``httpx.MockTransport`` here.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")
_REF_RE = re.compile(r"^[A-Za-z0-9_./@^~+-]{1,200}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

MAX_FILES = 50
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 5_000_000
MAX_BODY_CHARS = 65_536
MAX_TITLE_CHARS = 256
MAX_MESSAGE_CHARS = 10_000
MAX_LIST_ITEMS = 20
PULLS_PAGE_SIZE = 100


class WriteDenied(Exception):
    """A gate refused the write before anything was sent to GitHub."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- schemas

_REPO = {"type": "string", "description": "Repository as owner/name."}
_BODY = {"type": "string", "description": f"Markdown body (max {MAX_BODY_CHARS} characters)."}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "github_fork_repo",
        "write": True,
        "description": (
            "Fork a repository into your account (or an allowed organization). Forking is "
            "asynchronous: the result has ready=false and the fork may take a few seconds "
            "before branches or commits can be created. Forking an already-forked repo "
            "returns the existing fork. The destination owner must be in GITHUB_MCP_WRITE_OWNERS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {**_REPO, "description": "Source repository to fork, as owner/name."},
                "organization": {
                    "type": "string",
                    "description": "Fork into this organization instead of your own account.",
                },
                "name": {"type": "string", "description": "New name for the fork."},
                "default_branch_only": {"type": "boolean", "default": False},
            },
            "required": ["repo"],
        },
        "annotations": {"idempotentHint": True},
    },
    {
        "name": "github_create_repo",
        "write": True,
        "description": (
            "Create a new repository in your account, or in an organization via org. The "
            "owner must be in GITHUB_MCP_WRITE_OWNERS. Public by default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "org": {"type": "string", "description": "Organization login; omit for your own account."},
                "description": {"type": "string"},
                "private": {"type": "boolean", "default": False},
                "auto_init": {
                    "type": "boolean",
                    "default": False,
                    "description": "Create an initial commit with a README so branches and commits work immediately.",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "github_create_branch",
        "write": True,
        "description": (
            "Create a branch from a branch, tag or commit SHA (default: the repository's "
            "default branch). The repository owner must be in GITHUB_MCP_WRITE_OWNERS. "
            "Fails with BRANCH_EXISTS if the branch already exists."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": {"type": "string", "description": "New branch name."},
                "from_ref": {"type": "string", "description": "Branch, tag or SHA to start from."},
            },
            "required": ["repo", "branch"],
        },
    },
    {
        "name": "github_delete_branch",
        "write": True,
        "description": (
            "Delete a branch, e.g. to clean up a fork after its pull request was merged. The "
            "repository owner must be in GITHUB_MCP_WRITE_OWNERS and the default branch can "
            "never be deleted. Unless force=true, the branch's current head must have been "
            "merged through a pull request (in this repository or in the repository it was "
            "forked from) and must have no open pull request; otherwise it fails with "
            "BRANCH_NOT_MERGED or BRANCH_HAS_OPEN_PR and nothing is deleted. force=true "
            "deletes an unmerged branch (closing its open pull requests): use it only when "
            "the user explicitly asked to discard that work. The result includes deleted_sha, "
            "which github_create_branch can restore from while GitHub still keeps the commit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": {"type": "string", "description": "Branch to delete."},
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Delete even if the branch was not merged or has an open pull request.",
                },
                "expected_head_sha": {
                    "type": "string",
                    "description": "Optional: only delete if the branch is still at this SHA.",
                },
            },
            "required": ["repo", "branch"],
        },
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "github_commit_files",
        "write": True,
        "description": (
            "Create one commit on an existing branch that adds/updates files and/or deletes "
            "paths, atomically, via the Git Data API. Never force-pushes: if the branch moved "
            "(or does not match expected_head_sha) it fails with HEAD_MOVED and nothing is "
            f"overwritten. Limits: {MAX_FILES} paths, {MAX_FILE_BYTES} bytes per file, "
            f"{MAX_TOTAL_BYTES} bytes total. The repository owner must be in GITHUB_MCP_WRITE_OWNERS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": {"type": "string"},
                "message": {"type": "string", "description": "Commit message."},
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Repository-relative path."},
                            "content": {"type": "string"},
                            "encoding": {"type": "string", "enum": ["utf-8", "base64"], "default": "utf-8"},
                            "executable": {"type": "boolean", "default": False},
                        },
                        "required": ["path", "content"],
                    },
                },
                "delete_paths": {"type": "array", "items": {"type": "string"}},
                "expected_head_sha": {
                    "type": "string",
                    "description": "Optional: only commit if the branch is still at this SHA.",
                },
            },
            "required": ["repo", "branch", "message"],
        },
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "github_create_pr",
        "write": True,
        "description": (
            "Open a pull request. repo is the target (base) repository; head is a branch "
            "in it, or owner:branch for a branch in a fork. base defaults to the target's "
            "default branch. The target must be your own (GITHUB_MCP_WRITE_OWNERS) or listed "
            "in GITHUB_MCP_UPSTREAM_REPOS. Exception, only when the server sets "
            "GITHUB_MCP_PR_FROM_OWN_FORK=true: the target may be any repository if head is "
            "owner:branch and that owner is in GITHUB_MCP_WRITE_OWNERS (a PR from your own "
            "fork). A head without an owner prefix always needs an own or listed target; "
            "otherwise the call fails with REPO_NOT_ALLOWED."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "title": {"type": "string"},
                "head": {
                    "type": "string",
                    "description": (
                        "branch, or owner:branch for a fork. Use owner:branch (your own "
                        "account as owner) to open a PR against a repository that is not listed."
                    ),
                },
                "base": {"type": "string"},
                "body": _BODY,
                "draft": {"type": "boolean", "default": False},
                "maintainer_can_modify": {"type": "boolean", "default": True},
            },
            "required": ["repo", "title", "head"],
        },
    },
    {
        "name": "github_create_issue",
        "write": True,
        "description": (
            "Open an issue. The repository must be your own (GITHUB_MCP_WRITE_OWNERS) or "
            "listed in GITHUB_MCP_UPSTREAM_REPOS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "title": {"type": "string"},
                "body": _BODY,
                "labels": {"type": "array", "items": {"type": "string"}},
                "assignees": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["repo", "title"],
        },
    },
    {
        "name": "github_add_comment",
        "write": True,
        "description": (
            "Comment on an issue or on a pull request's conversation (not inline review "
            "comments). The repository must be your own (GITHUB_MCP_WRITE_OWNERS) or listed "
            "in GITHUB_MCP_UPSTREAM_REPOS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "issue_number": {"type": "integer", "description": "Issue or PR number."},
                "body": _BODY,
            },
            "required": ["repo", "issue_number", "body"],
        },
    },
]

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


# ---------------------------------------------------------------- gates


def _csv(value: str) -> list[str]:
    return [item.strip().lower() for item in (value or "").split(",") if item.strip()]


def _write_owners(settings: Any) -> list[str]:
    return _csv(getattr(settings, "github_write_owners", ""))


def _check_owner(settings: Any, owner: str) -> None:
    """Repositories, branches, commits and fork targets: own accounts only."""
    if owner.lower() not in _write_owners(settings):
        raise WriteDenied(
            "REPO_NOT_ALLOWED",
            f"{owner} is not in GITHUB_MCP_WRITE_OWNERS; code is only written under those owners",
        )


def _check_interact(settings: Any, repo: str) -> None:
    """Issues, PRs and comments: own accounts plus the upstream allowlist."""
    owner = repo.split("/", 1)[0].lower()
    if owner in _write_owners(settings):
        return
    for rule in _csv(getattr(settings, "github_upstream_repos", "")):
        if rule == repo.lower() or (rule.endswith("/*") and rule[:-2] == owner):
            return
    raise WriteDenied(
        "REPO_NOT_ALLOWED",
        f"{repo} is not in GITHUB_MCP_WRITE_OWNERS or GITHUB_MCP_UPSTREAM_REPOS",
    )


def _check_pr(settings: Any, repo: str, head_owner: str) -> None:
    """PRs: like ``_check_interact``, plus (opt-in) any target from an own fork.

    The exception needs an explicit ``owner:branch`` head whose owner is in
    ``GITHUB_MCP_WRITE_OWNERS``. A bare branch name means the branch lives in the
    target repository, so it never qualifies.
    """
    if (
        getattr(settings, "github_pr_from_own_fork", False) is True
        and head_owner
        and head_owner.lower() in _write_owners(settings)
    ):
        return
    try:
        _check_interact(settings, repo)
    except WriteDenied as denied:
        if getattr(settings, "github_pr_from_own_fork", False) is not True:
            raise
        raise WriteDenied(
            denied.code,
            f"{denied}; with GITHUB_MCP_PR_FROM_OWN_FORK a PR may also target it when head is "
            "owner:branch and that owner is in GITHUB_MCP_WRITE_OWNERS",
        ) from None


_WRITE_TIMES: deque[float] = deque()


def _take_rate_slot(settings: Any) -> None:
    limit = int(getattr(settings, "github_write_rate_per_hour", 30))
    now = time.monotonic()
    while _WRITE_TIMES and now - _WRITE_TIMES[0] > 3600:
        _WRITE_TIMES.popleft()
    if len(_WRITE_TIMES) >= limit:
        raise WriteDenied("RATE_LIMITED", f"write limit of {limit} per hour reached")
    _WRITE_TIMES.append(now)


def reset_rate_limit() -> None:
    """Test helper."""
    _WRITE_TIMES.clear()


# ---------------------------------------------------------------- validation


def _repo(value: str) -> str:
    if not _REPO_RE.fullmatch(value):
        raise ValueError("repo must be owner/repo")
    return value


def _name(value: str, field: str) -> str:
    if not _NAME_RE.fullmatch(value):
        raise ValueError(f"{field} contains invalid characters")
    return value


def _branch(value: str, field: str = "branch") -> str:
    if (
        not _BRANCH_RE.fullmatch(value)
        or ".." in value
        or value.startswith(("/", "-", "."))
        or value.endswith(("/", ".lock", "."))
        or "//" in value
    ):
        raise ValueError(f"{field} is not a valid branch name")
    return value


def _ref(value: str, field: str) -> str:
    if not _REF_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"{field} must be a branch, tag or commit SHA")
    return value


def _path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError("file path must be a non-empty string")
    parts = value.split("/")
    if value.startswith("/") or any(p in ("", ".", "..") for p in parts) or parts[0] == ".git":
        raise ValueError(f"invalid repository path: {value}")
    if any(c in value for c in "\0\r\n"):
        raise ValueError(f"invalid repository path: {value}")
    return value


def _text(arguments: dict[str, Any], name: str, *, required: bool, limit: int) -> str:
    value = required_str(arguments, name) if required else optional_str(arguments, name)
    if len(value) > limit:
        raise ValueError(f"{name} exceeds {limit} characters")
    return value


def _str_list(arguments: dict[str, Any], name: str) -> list[str]:
    value = arguments.get(name) or []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{name} must be a list of strings")
    if len(value) > MAX_LIST_ITEMS:
        raise ValueError(f"{name} accepts at most {MAX_LIST_ITEMS} items")
    return [v.strip() for v in value]


# ---------------------------------------------------------------- HTTP


async def _send(
    settings: Any,
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
) -> Any:
    """Call the GitHub API with the WRITE token. Never falls back to the read token."""
    token = getattr(settings, "github_write_token", "")
    if not token:
        raise WriteDenied("WRITE_DISABLED", "write token is not configured")
    resp = await github_http.request(
        method, path, token=token, timeout=getattr(settings, "github_timeout_seconds", 30.0),
        transport=_TRANSPORT, json=json,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else {}


async def _login(settings: Any) -> str:
    """Login of the account that owns the write token."""
    data = await _send(settings, "GET", "/user")
    login = data.get("login") if isinstance(data, dict) else None
    if not login:
        raise RuntimeError("could not resolve the write token's account")
    return str(login)


async def _default_branch(settings: Any, repo: str) -> str:
    data = await _send(settings, "GET", f"/repos/{repo}")
    branch = data.get("default_branch") if isinstance(data, dict) else None
    if not branch:
        raise RuntimeError(f"could not resolve the default branch of {repo}")
    return str(branch)


def _status(e: httpx.HTTPStatusError) -> int:
    return e.response.status_code


# ---------------------------------------------------------------- handlers


async def _fork_repo(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    organization = optional_str(arguments, "organization")
    name = optional_str(arguments, "name")
    if organization:
        _name(organization, "organization")
    if name:
        _name(name, "name")
    default_branch_only = optional_bool(arguments, "default_branch_only", False)

    destination = organization or await _login(settings)
    _check_owner(settings, destination)
    _take_rate_slot(settings)

    body: dict[str, Any] = {"default_branch_only": default_branch_only}
    if organization:
        body["organization"] = organization
    if name:
        body["name"] = name
    data = await _send(settings, "POST", f"/repos/{repo}/forks", json=body)
    return success(
        {
            "full_name": data.get("full_name"),
            "html_url": data.get("html_url"),
            "default_branch": data.get("default_branch"),
            "source": repo,
            "ready": False,
            "note": "GitHub creates forks asynchronously; wait a few seconds before branching or committing.",
        }
    )


async def _create_repo(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    name = _name(required_str(arguments, "name"), "name")
    org = optional_str(arguments, "org")
    if org:
        _name(org, "org")
    description = _text(arguments, "description", required=False, limit=350)
    private = optional_bool(arguments, "private", False)
    auto_init = optional_bool(arguments, "auto_init", False)

    owner = org or await _login(settings)
    _check_owner(settings, owner)
    _take_rate_slot(settings)

    body = {"name": name, "description": description, "private": private, "auto_init": auto_init}
    path = f"/orgs/{org}/repos" if org else "/user/repos"
    try:
        data = await _send(settings, "POST", path, json=body)
    except httpx.HTTPStatusError as e:
        if _status(e) == 422:
            return failure("REPO_EXISTS", f"{owner}/{name} already exists or the name is invalid")
        raise
    return success(
        {
            "full_name": data.get("full_name"),
            "html_url": data.get("html_url"),
            "private": data.get("private"),
            "default_branch": data.get("default_branch"),
        }
    )


async def _create_branch(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    branch = _branch(required_str(arguments, "branch"))
    from_ref = optional_str(arguments, "from_ref")
    if from_ref:
        _ref(from_ref, "from_ref")
    _check_owner(settings, repo.split("/", 1)[0])
    _take_rate_slot(settings)

    if not from_ref:
        from_ref = await _default_branch(settings, repo)
    try:
        commit = await _send(settings, "GET", f"/repos/{repo}/commits/{from_ref}")
    except httpx.HTTPStatusError as e:
        if _status(e) in (404, 422):
            return failure("REF_NOT_FOUND", f"{from_ref} does not exist in {repo}")
        raise
    sha = commit.get("sha")
    try:
        await _send(settings, "POST", f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})
    except httpx.HTTPStatusError as e:
        if _status(e) == 422:
            return failure("BRANCH_EXISTS", f"{branch} already exists in {repo}")
        raise
    return success(
        {
            "repo": repo,
            "branch": branch,
            "sha": sha,
            "from_ref": from_ref,
            "html_url": f"https://github.com/{repo}/tree/{branch}",
        }
    )


class _TooManyPulls(Exception):
    """The PR list for a branch did not fit in one page, so it cannot be trusted."""


async def _merged_pull(settings: Any, repo: str, info: dict[str, Any], branch: str, head_sha: str) -> tuple[str | None, str | None]:
    """Look for pull requests from ``repo``'s ``branch``.

    Returns ``(merged_url, open_url)``: a PR that merged exactly ``head_sha`` and a
    still-open PR, each None when absent. PRs live in the base repository, so a
    fork's parent and source are searched as well as the repository itself.
    """
    owner = repo.split("/", 1)[0]
    targets = [repo]
    for key in ("parent", "source"):
        full_name = (info.get(key) or {}).get("full_name")
        if (
            isinstance(full_name, str)
            and _REPO_RE.fullmatch(full_name)
            and full_name.lower() not in [t.lower() for t in targets]
        ):
            targets.append(full_name)

    merged_url: str | None = None
    open_url: str | None = None
    for target in targets:
        pulls = await _send(
            settings,
            "GET",
            f"/repos/{target}/pulls?state=all&head={owner}:{branch}&per_page={PULLS_PAGE_SIZE}",
        )
        if isinstance(pulls, list) and len(pulls) >= PULLS_PAGE_SIZE:
            # Only one page is read; an open PR could be on a later one. Fail closed.
            raise _TooManyPulls(target)
        for pull in pulls if isinstance(pulls, list) else []:
            head = pull.get("head") or {}
            # ``head=owner:branch`` also matches the same branch name in the owner's other repos.
            if str((head.get("repo") or {}).get("full_name", "")).lower() != repo.lower():
                continue
            if pull.get("state") == "open":
                open_url = open_url or pull.get("html_url")
            elif pull.get("merged_at") and head.get("sha") == head_sha:
                merged_url = merged_url or pull.get("html_url")
    return merged_url, open_url


async def _delete_branch(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    branch = _branch(required_str(arguments, "branch"))
    force = optional_bool(arguments, "force", False)
    expected = optional_str(arguments, "expected_head_sha")
    if expected and not _SHA_RE.fullmatch(expected):
        raise ValueError("expected_head_sha must be a 40-character commit SHA")
    _check_owner(settings, repo.split("/", 1)[0])
    _take_rate_slot(settings)

    info = await _send(settings, "GET", f"/repos/{repo}")
    default = info.get("default_branch") if isinstance(info, dict) else None
    if not default:
        raise RuntimeError(f"could not resolve the default branch of {repo}")
    if branch == default:
        return failure("DEFAULT_BRANCH", f"{branch} is the default branch of {repo} and is never deleted")

    try:
        ref = await _send(settings, "GET", f"/repos/{repo}/git/ref/heads/{branch}")
    except httpx.HTTPStatusError as e:
        if _status(e) in (404, 409):
            return failure("BRANCH_NOT_FOUND", f"{branch} does not exist in {repo}")
        raise
    if not isinstance(ref, dict) or ref.get("ref") != f"refs/heads/{branch}":
        return failure("BRANCH_NOT_FOUND", f"{branch} does not exist in {repo}")
    head_sha = ref["object"]["sha"]
    if expected and expected != head_sha:
        return failure("HEAD_MOVED", f"{branch} is at {head_sha}, not {expected}; nothing was deleted")

    merged_url: str | None = None
    if not force:
        try:
            merged_url, open_url = await _merged_pull(settings, repo, info, branch, head_sha)
        except _TooManyPulls as e:
            return failure(
                "TOO_MANY_PULLS",
                f"{e} has {PULLS_PAGE_SIZE} or more pull requests from {branch}, too many to "
                "check for open ones; nothing was deleted. Pass force=true only if the user "
                "wants to delete it anyway",
            )
        if open_url:
            return failure(
                "BRANCH_HAS_OPEN_PR",
                f"{branch} still has an open pull request ({open_url}); nothing was deleted",
            )
        if not merged_url:
            return failure(
                "BRANCH_NOT_MERGED",
                f"no merged pull request contains the current head of {branch} ({head_sha}); "
                "nothing was deleted. Pass force=true only if the user wants to discard it",
            )

    try:
        await _send(settings, "DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
    except httpx.HTTPStatusError as e:
        if _status(e) == 422:
            return failure("DELETE_REJECTED", f"GitHub refused to delete {branch}: {e.response.text[:300]}")
        raise
    return success(
        {
            "repo": repo,
            "branch": branch,
            "deleted_sha": head_sha,
            "merged_pr": merged_url,
            "forced": force,
            "note": "To restore, call github_create_branch with from_ref set to deleted_sha.",
        }
    )


def _decode_files(arguments: dict[str, Any]) -> tuple[list[tuple[str, bytes, bool]], list[str]]:
    files = arguments.get("files") or []
    deletes = arguments.get("delete_paths") or []
    if not isinstance(files, list) or not isinstance(deletes, list):
        raise ValueError("files and delete_paths must be lists")
    if not files and not deletes:
        raise ValueError("files or delete_paths is required")
    if len(files) + len(deletes) > MAX_FILES:
        raise ValueError(f"at most {MAX_FILES} paths per commit")

    decoded: list[tuple[str, bytes, bool]] = []
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("each file must be an object with path and content")
        path = _path(item.get("path"))
        content = item.get("content")
        if not isinstance(content, str):
            raise ValueError(f"{path}: content must be a string")
        encoding = item.get("encoding") or "utf-8"
        if encoding == "utf-8":
            raw = content.encode("utf-8")
        elif encoding == "base64":
            try:
                raw = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"{path}: content is not valid base64") from exc
        else:
            raise ValueError(f"{path}: encoding must be utf-8 or base64")
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"{path} exceeds {MAX_FILE_BYTES} bytes")
        total += len(raw)
        decoded.append((path, raw, bool(item.get("executable"))))
    if total > MAX_TOTAL_BYTES:
        raise ValueError(f"commit exceeds {MAX_TOTAL_BYTES} bytes")

    delete_paths = [_path(p) for p in deletes]
    paths = [p for p, _, _ in decoded] + delete_paths
    if len(set(paths)) != len(paths):
        raise ValueError("each path may appear only once per commit")
    return decoded, delete_paths


async def _commit_files(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    branch = _branch(required_str(arguments, "branch"))
    message = _text(arguments, "message", required=True, limit=MAX_MESSAGE_CHARS)
    expected = optional_str(arguments, "expected_head_sha")
    if expected and not _SHA_RE.fullmatch(expected):
        raise ValueError("expected_head_sha must be a 40-character commit SHA")
    files, deletes = _decode_files(arguments)
    _check_owner(settings, repo.split("/", 1)[0])
    _take_rate_slot(settings)

    try:
        ref = await _send(settings, "GET", f"/repos/{repo}/git/ref/heads/{branch}")
    except httpx.HTTPStatusError as e:
        if _status(e) == 404:
            return failure("BRANCH_NOT_FOUND", f"{branch} does not exist in {repo}; create it first")
        if _status(e) == 409:
            return failure("EMPTY_REPOSITORY", f"{repo} has no commits; create it with auto_init=true")
        raise
    head_sha = ref["object"]["sha"]
    if expected and expected != head_sha:
        return failure("HEAD_MOVED", f"{branch} is at {head_sha}, not {expected}; nothing was committed")
    base_tree = (await _send(settings, "GET", f"/repos/{repo}/git/commits/{head_sha}"))["tree"]["sha"]

    blob_slots = asyncio.Semaphore(5)

    async def upload_blob(path: str, raw: bytes, executable: bool) -> dict[str, Any]:
        async with blob_slots:
            blob = await _send(
                settings,
                "POST",
                f"/repos/{repo}/git/blobs",
                json={"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"},
            )
        return {"path": path, "mode": "100755" if executable else "100644", "type": "blob", "sha": blob["sha"]}

    uploads = [asyncio.create_task(upload_blob(*file)) for file in files]
    try:
        tree = await asyncio.gather(*uploads)
    except BaseException:
        for upload in uploads:
            upload.cancel()
        await asyncio.gather(*uploads, return_exceptions=True)
        raise
    # A null sha removes the path from the new tree.
    tree += [{"path": path, "mode": "100644", "type": "blob", "sha": None} for path in deletes]

    new_tree = await _send(
        settings, "POST", f"/repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": tree}
    )
    commit = await _send(
        settings,
        "POST",
        f"/repos/{repo}/git/commits",
        json={"message": message, "tree": new_tree["sha"], "parents": [head_sha]},
    )
    try:
        await _send(
            settings,
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{branch}",
            json={"sha": commit["sha"], "force": False},
        )
    except httpx.HTTPStatusError as e:
        if _status(e) == 422:
            return failure("HEAD_MOVED", f"{branch} moved during the commit; nothing was overwritten")
        raise
    return success(
        {
            "repo": repo,
            "branch": branch,
            "sha": commit["sha"],
            "parent": head_sha,
            "files": len(files),
            "deleted": len(deletes),
            "bytes": sum(len(raw) for _, raw, _ in files),
            "html_url": f"https://github.com/{repo}/commit/{commit['sha']}",
        }
    )


async def _create_pr(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    title = _text(arguments, "title", required=True, limit=MAX_TITLE_CHARS)
    head = required_str(arguments, "head")
    head_owner, colon, head_branch = head.rpartition(":")
    if colon:
        _name(head_owner, "head owner")
    _branch(head_branch, "head")
    base = optional_str(arguments, "base")
    if base:
        _branch(base, "base")
    body = _text(arguments, "body", required=False, limit=MAX_BODY_CHARS)
    draft = optional_bool(arguments, "draft", False)
    maintainer_can_modify = optional_bool(arguments, "maintainer_can_modify", True)
    _check_pr(settings, repo, head_owner)
    _take_rate_slot(settings)

    if not base:
        base = await _default_branch(settings, repo)
    try:
        data = await _send(
            settings,
            "POST",
            f"/repos/{repo}/pulls",
            json={
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "draft": draft,
                "maintainer_can_modify": maintainer_can_modify,
            },
        )
    except httpx.HTTPStatusError as e:
        if _status(e) == 422:
            return failure("PR_INVALID", f"GitHub rejected the PR: {e.response.text[:300]}")
        raise
    return success(
        {
            "number": data.get("number"),
            "html_url": data.get("html_url"),
            "state": data.get("state"),
            "draft": data.get("draft"),
            "head": head,
            "base": base,
        }
    )


async def _create_issue(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    title = _text(arguments, "title", required=True, limit=MAX_TITLE_CHARS)
    body = _text(arguments, "body", required=False, limit=MAX_BODY_CHARS)
    labels = _str_list(arguments, "labels")
    assignees = _str_list(arguments, "assignees")
    _check_interact(settings, repo)
    _take_rate_slot(settings)

    payload: dict[str, Any] = {"title": title, "body": body}
    if labels:
        payload["labels"] = labels
    if assignees:
        payload["assignees"] = assignees
    data = await _send(settings, "POST", f"/repos/{repo}/issues", json=payload)
    return success({"number": data.get("number"), "html_url": data.get("html_url"), "state": data.get("state")})


async def _add_comment(arguments: dict[str, Any], settings: Any) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    issue_number = required_int(arguments, "issue_number")
    body = _text(arguments, "body", required=True, limit=MAX_BODY_CHARS)
    _check_interact(settings, repo)
    _take_rate_slot(settings)

    data = await _send(settings, "POST", f"/repos/{repo}/issues/{issue_number}/comments", json={"body": body})
    return success({"id": data.get("id"), "html_url": data.get("html_url"), "issue_number": issue_number})


HANDLERS: dict[str, Callable[[dict[str, Any], Any], Awaitable[dict[str, Any]]]] = {
    "github_fork_repo": _fork_repo,
    "github_create_repo": _create_repo,
    "github_create_branch": _create_branch,
    "github_delete_branch": _delete_branch,
    "github_commit_files": _commit_files,
    "github_create_pr": _create_pr,
    "github_create_issue": _create_issue,
    "github_add_comment": _add_comment,
}

from __future__ import annotations

import asyncio
import re
from array import array
from fnmatch import fnmatchcase
from itertools import accumulate
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

from . import github_http, shaping
from . import write as write_tools
from .mcp import (
    failure,
    optional_bool,
    optional_int,
    optional_str,
    required_int,
    required_str,
    success,
)
from .settings import Settings

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ORG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9_./:@^~+-]+$")
_VISIBILITIES = ("all", "public", "private")
GITHUB_COMPARE_FILE_CAP = 300

# Test hook: unit tests install an ``httpx.MockTransport`` here.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_FIELDS_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Optional field paths to return from the raw GitHub object instead of the default "
        "summary, e.g. [\"head.sha\", \"labels.name\"]. Dot paths map over lists. "
        "Result is keyed by the requested paths."
    ),
}
_RAW_SCHEMA = {
    "type": "boolean",
    "default": False,
    "description": "Return the unmodified GitHub API payload (large; escape hatch only).",
}
_REPO_SCHEMA = {"type": "string", "description": "Repository as owner/name."}
_SEARCH_SORTS = (
    "best-match", "comments", "reactions", "reactions-+1", "reactions--1", "reactions-smile",
    "reactions-thinking_face", "reactions-heart", "reactions-tada", "interactions", "created", "updated",
)
_SEARCH_PROPS = {
    "repo": _REPO_SCHEMA,
    "scope": {"type": "string", "default": "", "description": "Search scope when repo is omitted, e.g. org:langgenius."},
    "query": {"type": "string"},
    "limit": {"type": "integer", "default": 5, "maximum": 30},
    "page": {"type": "integer", "default": 1, "description": "1-based page number."},
    "sort": {"type": "string", "enum": list(_SEARCH_SORTS), "default": "best-match"},
}
_PATCH_PROPS = {
    "path_glob": {"type": "string", "default": "", "description": "Glob matched against each file's repository-relative path."},
    "max_total_patch_chars": {
        "type": "integer", "default": 30_000, "minimum": 0,
        "description": "Total character budget for patches in the compact response; 0 omits patches.",
    },
}
_LATEST_PROP = {
    "type": "boolean", "default": False,
    "description": "Return the latest requested number of comments in chronological order, overriding the page number.",
}


def _page_props(default: int) -> dict[str, Any]:
    return {
        "page": {"type": "integer", "default": 1, "description": "1-based page number."},
        "per_page": {"type": "integer", "default": default, "description": "Items per page (max 100)."},
    }


def _body_prop(default: int, what: str = "body") -> dict[str, Any]:
    return {
        "type": "integer",
        "default": default,
        "description": f"Truncate {what} to this many characters; 0 omits it.",
    }


TOOLS = [
    {
        "name": "github_search_prs",
        "description": (
            "Search GitHub pull requests for known fixes. Returns compact items "
            "(number, title, state, merged_at, labels, body snippet, html_url). When nothing "
            "matches, repo_access tells whether the repository is accessible at all; an "
            "invisible repository fails with code REPO_NOT_ACCESSIBLE plus repo_access."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_SEARCH_PROPS,
                "max_body_chars": _body_prop(300, "each item's body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["query"],
            "anyOf": [{"required": ["repo"]}, {"required": ["scope"]}],
        },
    },
    {
        "name": "github_get_pr",
        "description": (
            "Read a GitHub pull request by repo and PR number. Returns key fields only "
            "(state, draft/merged, base/head ref+sha+repo, labels, reviewers, size, body, "
            "html_url); use fields or raw for more. Use github_get_pr_files / "
            "github_list_pr_commits for the diff and commits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "pr_number": {"type": "integer"},
                "max_body_chars": _body_prop(8000),
                "include_files": {"type": "boolean", "default": False},
                "include_reviews": {"type": "boolean", "default": False},
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "pr_number"],
        },
    },
    {
        "name": "github_get_pr_files",
        "description": (
            "List files changed by a GitHub pull request (filename, status, additions, "
            "deletions, changes, previous_filename). Optional truncated patch. Paginated; "
            "has_next_page tells whether more files exist (GitHub caps at 3000 files)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "pr_number": {"type": "integer"},
                **_page_props(30),
                **_PATCH_PROPS,
                "include_patch": {"type": "boolean", "default": False},
                "max_patch_chars": {
                    "type": "integer",
                    "default": 2000,
                    "description": "Truncate each file's patch to this many characters.",
                },
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "pr_number"],
        },
    },
    {
        "name": "github_list_pr_reviews",
        "description": (
            "List pull request reviews and inline diff comments, including reviewers, review states, "
            "and file paths and line numbers. The same page and page size apply to each list."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "pr_number": {"type": "integer"},
                **_page_props(30),
                "max_body_chars": _body_prop(2000, "each review or comment body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "pr_number"],
        },
    },
    {
        "name": "github_list_pr_commits",
        "description": (
            "List commits of a GitHub pull request (sha, first message line, author, date, "
            "html_url). Paginated; GitHub returns at most 250 commits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "pr_number": {"type": "integer"},
                **_page_props(30),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "pr_number"],
        },
    },
    {
        "name": "github_compare",
        "description": (
            "Compare two refs (base...head: branches, tags or SHAs) in a GitHub repository. "
            "Returns status, ahead_by, behind_by, total_commits and truncated compact lists "
            "of commits and files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "base": {"type": "string", "description": "Base ref (branch, tag or SHA)."},
                "head": {
                    "type": "string",
                    "description": "Head ref (branch, tag, SHA, or owner:branch for forks).",
                },
                "max_commits": {"type": "integer", "default": 50},
                "max_files": {"type": "integer", "default": 100},
                **_PATCH_PROPS,
                "include_patch": {"type": "boolean", "default": False},
                "max_patch_chars": {"type": "integer", "default": 1000},
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "base", "head"],
        },
    },
    {
        "name": "github_search_issues",
        "description": (
            "Search GitHub issues for bug reports, regressions, and known limitations. "
            "Returns compact items. When nothing matches, repo_access tells whether the "
            "repository is accessible and whether issues are enabled; an invisible "
            "repository fails with code REPO_NOT_ACCESSIBLE plus repo_access."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_SEARCH_PROPS,
                "max_body_chars": _body_prop(300, "each item's body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["query"],
            "anyOf": [{"required": ["repo"]}, {"required": ["scope"]}],
        },
    },
    {
        "name": "github_get_issue",
        "description": (
            "Read a GitHub issue (or PR conversation) by repo and number. Returns "
            "data.issue with key fields and, by default, data.comments with the first page "
            "of comments (user, created_at, body, html_url)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "issue_number": {"type": "integer"},
                "latest": _LATEST_PROP,
                "include_comments": {"type": "boolean", "default": True},
                "comments_page": {"type": "integer", "default": 1},
                "comments_per_page": {"type": "integer", "default": 30},
                "max_body_chars": _body_prop(8000, "the issue body"),
                "comment_max_body_chars": _body_prop(2000, "each comment body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "issue_number"],
        },
    },
    {
        "name": "github_list_issue_comments",
        "description": (
            "List comments on a GitHub issue or PR conversation (user, created_at, body, "
            "html_url), oldest first. Paginated. PR review (diff) comments are not included."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "issue_number": {"type": "integer"},
                **_page_props(30),
                "latest": _LATEST_PROP,
                "max_body_chars": _body_prop(2000, "each comment body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo", "issue_number"],
        },
    },
    {
        "name": "github_list_releases",
        "description": (
            "List GitHub releases of a repository, newest first (tag_name, name, draft, "
            "prerelease, published_at, html_url, truncated body). Paginated."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                **_page_props(10),
                "max_body_chars": _body_prop(1000, "each release body"),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo"],
        },
    },
    {
        "name": "github_get_release",
        "description": (
            "Read one GitHub release by tag, or the latest published release when tag is "
            "omitted. Returns key fields, body and asset names/sizes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "tag": {"type": "string", "description": "Release tag, e.g. 1.9.0. Omit for latest."},
                "max_body_chars": _body_prop(8000),
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["repo"],
        },
    },
    {
        "name": "github_code_search",
        "description": (
            "Search GitHub code without local clones (default branch only). Narrow with "
            "repo (owner/name, takes precedence over scope), scope (org or owner/repo), "
            "path and language. Results can include private repositories visible to the "
            "token: every item carries repository.full_name and repository.private; use "
            "visibility to filter. A repo-scoped search on an invisible repository fails "
            "with code REPO_NOT_ACCESSIBLE plus repo_access. For version- or tag-specific "
            "Dify source, keep using dify-source."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "repo": {
                    "type": "string",
                    "description": "Optional owner/name; adds a repo: qualifier instead of scope.",
                },
                "scope": {"type": "string", "default": "langgenius"},
                "language": {"type": "string"},
                "path": {"type": "string"},
                "visibility": {
                    "type": "string",
                    "enum": list(_VISIBILITIES),
                    "default": "all",
                    "description": "Filter results by repository visibility.",
                },
                "limit": {"type": "integer", "default": 10},
                "fields": _FIELDS_SCHEMA,
                "raw": _RAW_SCHEMA,
            },
            "required": ["query"],
        },
    },
    {
        "name": "github_get_file",
        "description": (
            "Read one file (or list one directory) from a repository at a branch, tag or SHA "
            "(default: the default branch). Text is returned decoded and truncated to "
            "max_chars; use sha with github_commit_files' expected_head_sha workflow."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_SCHEMA,
                "path": {"type": "string", "description": "Repository-relative path; empty for the root."},
                "ref": {"type": "string", "description": "Branch, tag or commit SHA."},
                "start_line": {"type": "integer", "minimum": 1, "description": "First line to return (1-based)."},
                "end_line": {"type": "integer", "minimum": 1, "description": "Last line to return (inclusive)."},
                "max_chars": {
                    "type": "integer",
                    "default": 20000,
                    "description": "Truncate decoded text to this many characters.",
                },
            },
            "required": ["repo"],
        },
    },
]

TOOLS = TOOLS + write_tools.TOOLS
WRITE_TOOL_NAMES = write_tools.TOOL_NAMES


class _Output:
    """How to render GitHub objects: default summary, selected fields, or raw."""

    def __init__(self, arguments: dict[str, Any]) -> None:
        self.raw = optional_bool(arguments, "raw", False)
        self.fields = shaping.parse_fields(arguments.get("fields"))
        if self.raw and self.fields:
            raise ValueError("use either fields or raw, not both")

    @property
    def mode(self) -> str:
        return "raw" if self.raw else ("fields" if self.fields else "summary")

    def render(self, obj: Any, shaper: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
        if self.raw or not isinstance(obj, dict):
            return obj
        if self.fields:
            return shaping.select_fields(obj, self.fields)
        return shaper(obj)

    def render_list(self, items: Any, shaper: Callable[[dict[str, Any]], dict[str, Any]]) -> list[Any]:
        if not isinstance(items, list):
            return []
        return [self.render(item, shaper) for item in items]


async def handle(name: str, arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    handler = _HANDLERS.get(name)
    if handler is None:
        return failure("UNKNOWN_TOOL", f"unknown tool: {name}")
    if name in WRITE_TOOL_NAMES and not getattr(settings, "write_active", False):
        return failure("WRITE_DISABLED", "write tools are disabled on this server")
    try:
        return await handler(arguments, settings)
    except write_tools.WriteDenied as e:
        return failure(e.code, str(e))
    except ValueError as e:
        return failure("BAD_ARGUMENT", str(e))
    except httpx.HTTPError as e:
        return github_http.error_payload(e)
    except Exception as e:  # noqa: BLE001
        return failure("INTERNAL_ERROR", str(e))


async def _search_prs(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return await _search_issue_like(arguments, settings, kind="pr")


async def _search_issues(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return await _search_issue_like(arguments, settings, kind="issue")


async def _search_issue_like(
    arguments: dict[str, Any], settings: Settings, *, kind: str
) -> dict[str, Any]:
    repo = optional_str(arguments, "repo")
    if repo:
        repo = _repo(repo)
        qualifier = f"repo:{repo}"
    else:
        qualifier, repo = _search_scope(optional_str(arguments, "scope"))
    query = required_str(arguments, "query")
    limit = optional_int(arguments, "limit", 5, minimum=1, maximum=30)
    page = optional_int(arguments, "page", 1, maximum=1000)
    sort = optional_str(arguments, "sort", "best-match") or "best-match"
    if sort not in _SEARCH_SORTS:
        raise ValueError("sort must be a supported GitHub issue search sort")
    max_body = _body_limit(arguments, "max_body_chars", 300)
    out = _Output(arguments)
    full_query = f"{qualifier} is:{kind} {query}"
    params = {"q": full_query, "per_page": str(limit), "page": str(page)}
    if sort != "best-match":
        params["sort"] = sort
    blocked = _cached_search_denial(settings, repo)
    if blocked is not None:
        return blocked
    try:
        response = await _get(settings, "/search/issues", params=params)
    except httpx.HTTPStatusError as e:
        explained = await _search_error_repo_access(e, settings, repo, purpose=kind)
        if explained is None:
            raise
        return explained
    data = _decode_object(response)
    if out.raw:
        return success(data)
    items = data.get("items") or []
    result: dict[str, Any] = {
        "query": full_query,
        "total_count": data.get("total_count"),
        "incomplete_results": data.get("incomplete_results"),
        "page": page,
        "per_page": limit,
        "has_next_page": "next" in response.links,
        "items": out.render_list(
            items, lambda item: shaping.shape_search_issue(item, max_body_chars=max_body)
        ),
    }
    if not items and repo:
        result["repo_access"] = await _repo_access(settings, repo, purpose=kind)
    return success(result)


def _search_scope(scope: str) -> tuple[str, str]:
    if not scope:
        raise ValueError("repo is required when scope is omitted")
    kind, separator, value = scope.partition(":")
    if not separator:
        value = scope
        kind = "repo" if "/" in scope else "org"
    if kind == "repo":
        return f"repo:{_repo(value)}", value
    if kind not in {"org", "user"} or not _ORG_RE.fullmatch(value):
        raise ValueError("scope must be an org, user or repository qualifier")
    return f"{kind}:{value}", ""


async def _get_pr(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    pr_number = required_int(arguments, "pr_number")
    max_body = _body_limit(arguments, "max_body_chars", 8000)
    out = _Output(arguments)
    include_files = optional_bool(arguments, "include_files", False)
    include_reviews = optional_bool(arguments, "include_reviews", False)
    path = f"/repos/{repo}/pulls/{pr_number}"
    if not include_files and not include_reviews:
        data = await _request(settings, path)
        return success(out.render(data, lambda raw: shaping.shape_pr(raw, max_body_chars=max_body)))

    parts = {"pr": _request(settings, path)}
    nested_args = {"repo": repo, "pr_number": pr_number}
    if include_files:
        parts["files"] = _pr_files(nested_args, settings)
    if include_reviews:
        parts["reviews"] = _pr_reviews(nested_args, settings)
    resolved = await asyncio.gather(*parts.values(), return_exceptions=True)
    result: dict[str, Any] = {}
    for key, value in zip(parts, resolved, strict=True):
        if isinstance(value, BaseException):
            raise value
        result[key] = value
    result["pr"] = out.render(result["pr"], lambda raw: shaping.shape_pr(raw, max_body_chars=max_body))
    return success(result)


async def _get_pr_files(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return success(await _pr_files(arguments, settings))


async def _pr_files(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    pr_number = required_int(arguments, "pr_number")
    page, per_page = _pagination(arguments, 30)
    path_glob = optional_str(arguments, "path_glob")
    out = _Output(arguments)
    patches = _FilePatches(arguments, default_per_file=2000)
    items, has_next = await _request_list(
        settings,
        f"/repos/{repo}/pulls/{pr_number}/files",
        params={"page": str(page), "per_page": str(per_page)},
    )
    files = out.render_list(_filter_files(items, path_glob), patches.shape)
    return {
        "pr_number": pr_number,
        "page": page,
        "per_page": per_page,
        "has_next_page": has_next,
        "count": len(files),
        "files": files,
    }


async def _list_pr_reviews(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return success(await _pr_reviews(arguments, settings))


async def _pr_reviews(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    pr_number = required_int(arguments, "pr_number")
    page, per_page = _pagination(arguments, 30)
    max_body = _body_limit(arguments, "max_body_chars", 2000)
    out = _Output(arguments)
    path = f"/repos/{repo}/pulls/{pr_number}"
    params = {"page": str(page), "per_page": str(per_page)}
    results = await asyncio.gather(
        _request_list(settings, f"{path}/reviews", params=params),
        _request_list(settings, f"{path}/comments", params=params),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    (reviews, more_reviews), (comments, more_comments) = results
    return {
        "pr_number": pr_number,
        "page": page,
        "per_page": per_page,
        "has_next_page": more_reviews or more_comments,
        "reviews_has_next_page": more_reviews,
        "diff_comments_has_next_page": more_comments,
        "reviews": out.render_list(reviews, lambda raw: shaping.shape_review(raw, max_body_chars=max_body)),
        "diff_comments": out.render_list(
            comments, lambda raw: shaping.shape_diff_comment(raw, max_body_chars=max_body)
        ),
    }


async def _list_pr_commits(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    pr_number = required_int(arguments, "pr_number")
    page, per_page = _pagination(arguments, 30)
    out = _Output(arguments)
    items, has_next = await _request_list(
        settings,
        f"/repos/{repo}/pulls/{pr_number}/commits",
        params={"page": str(page), "per_page": str(per_page)},
    )
    commits = out.render_list(items, shaping.shape_commit)
    return success(
        {
            "pr_number": pr_number,
            "page": page,
            "per_page": per_page,
            "has_next_page": has_next,
            "count": len(commits),
            "commits": commits,
        }
    )


async def _compare(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    base = _git_ref(required_str(arguments, "base"), "base")
    head = _git_ref(required_str(arguments, "head"), "head")
    max_commits = optional_int(arguments, "max_commits", 50, minimum=0, maximum=250)
    max_files = optional_int(arguments, "max_files", 100, minimum=0, maximum=GITHUB_COMPARE_FILE_CAP)
    path_glob = optional_str(arguments, "path_glob")
    patches = _FilePatches(arguments, default_per_file=1000)
    out = _Output(arguments)
    basehead = quote(f"{base}...{head}", safe="/:@^~+")
    params = {"per_page": "1"} if max_commits == 0 else None
    data = await _request(settings, f"/repos/{repo}/compare/{basehead}", params=params)
    files = data.get("files") if isinstance(data.get("files"), list) else []
    matching_files = _filter_files(files, path_glob)
    if out.mode != "summary":
        if path_glob and isinstance(data.get("files"), list):
            data = {**data, "files": matching_files}
        return success(out.render(data, lambda raw: raw))

    commits = data.get("commits") if isinstance(data.get("commits"), list) else []
    result: dict[str, Any] = {
        "base": base,
        "head": head,
        "status": data.get("status"),
        "ahead_by": data.get("ahead_by"),
        "behind_by": data.get("behind_by"),
        "total_commits": data.get("total_commits"),
        "merge_base_sha": (data.get("merge_base_commit") or {}).get("sha"),
        "html_url": data.get("html_url"),
        "commits": [shaping.shape_commit(c) for c in commits[:max_commits] if isinstance(c, dict)],
        "commits_returned_by_github": len(commits),
        "commits_omitted": max(0, len(commits) - max_commits),
        "files": [patches.shape(file) for file in matching_files[:max_files] if isinstance(file, dict)],
        "files_returned_by_github": len(files),
        "files_omitted": max(0, len(matching_files) - max_files),
    }
    if path_glob:
        result["files_filtered_out"] = len(files) - len(matching_files)
    notes = []
    total_commits = data.get("total_commits")
    if max_commits and isinstance(total_commits, int) and total_commits > len(commits):
        notes.append(
            f"GitHub listed {len(commits)} of {total_commits} commits (oldest first); "
            "use github_list_pr_commits or narrower refs for the rest."
        )
    if len(files) >= GITHUB_COMPARE_FILE_CAP:
        notes.append(f"GitHub returns at most {GITHUB_COMPARE_FILE_CAP} files for a comparison.")
    if notes:
        result["notes"] = notes
    return success(result)


_GENERATED_LOCKFILES = {
    "bun.lock", "bun.lockb", "cargo.lock", "composer.lock", "deno.lock", "gemfile.lock",
    "go.sum", "package-lock.json", "pipfile.lock", "pnpm-lock.yaml", "poetry.lock",
    "pubspec.lock", "uv.lock", "yarn.lock",
}
_GENERATED_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".min.css", ".js.map", ".css.map")


def _filter_files(files: list[Any], path_glob: str) -> list[Any]:
    if not path_glob:
        return files
    return [
        file for file in files
        if isinstance(file, dict) and fnmatchcase(file.get("filename") or "", path_glob)
    ]


class _FilePatches:
    def __init__(self, arguments: dict[str, Any], *, default_per_file: int) -> None:
        self.include = optional_bool(arguments, "include_patch", False)
        self.per_file = optional_int(arguments, "max_patch_chars", default_per_file, maximum=50_000)
        self.remaining = optional_int(
            arguments, "max_total_patch_chars", 30_000, minimum=0, maximum=15_000_000
        )

    def shape(self, raw: dict[str, Any]) -> dict[str, Any]:
        if not self.include or raw.get("patch") is None:
            return shaping.shape_file(raw, include_patch=self.include)
        name = (raw.get("filename") or "").rsplit("/", 1)[-1].lower()
        if name in _GENERATED_LOCKFILES or name.endswith(_GENERATED_SUFFIXES):
            return {**shaping.shape_file(raw), "patch_omitted_reason": "generated_file"}
        if self.remaining == 0:
            return {**shaping.shape_file(raw), "patch_omitted_reason": "total_patch_budget"}
        result = shaping.shape_file(raw, include_patch=True, max_patch_chars=min(self.per_file, self.remaining))
        self.remaining -= len(result.get("patch", ""))
        return result


async def _get_issue(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    issue_number = required_int(arguments, "issue_number")
    include_comments = optional_bool(arguments, "include_comments", True)
    latest = optional_bool(arguments, "latest", False)
    page = optional_int(arguments, "comments_page", 1, maximum=1000)
    per_page = optional_int(arguments, "comments_per_page", 30)
    max_body = _body_limit(arguments, "max_body_chars", 8000)
    comment_max_body = _body_limit(arguments, "comment_max_body_chars", 2000)
    out = _Output(arguments)
    path = f"/repos/{repo}/issues/{issue_number}"
    # The issue's count lets us skip a comments call entirely for empty issues.
    data = await _request(settings, path)
    result: dict[str, Any] = {
        "issue": out.render(data, lambda raw: shaping.shape_issue(raw, max_body_chars=max_body)),
    }
    if include_comments:
        total = _comment_count(data)
        if latest:
            page = _last_page(total, per_page)
        comments: dict[str, Any] = {
            "total": total,
            "page": page,
            "per_page": per_page,
            "has_next_page": False,
            "items": [],
        }
        if total:
            try:
                items, has_next = await _issue_comment_page(
                    settings, path, page, per_page, latest_total=total if latest else None
                )
            except Exception as e:  # noqa: BLE001 - comments must not break the issue read
                comments["error"] = _describe_error(e)
                if isinstance(e, httpx.HTTPError):
                    error = github_http.error_payload(e)
                    comments.update({k: v for k, v in error.items() if k not in {"success", "error"}})
            else:
                comments["has_next_page"] = has_next
                comments["items"] = _render_comments(out, items, comment_max_body)
        result["comments"] = comments
    return success(result)


async def _list_issue_comments(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    issue_number = required_int(arguments, "issue_number")
    page, per_page = _pagination(arguments, 30)
    max_body = _body_limit(arguments, "max_body_chars", 2000)
    latest = optional_bool(arguments, "latest", False)
    out = _Output(arguments)
    path = f"/repos/{repo}/issues/{issue_number}"
    total = _comment_count(await _request(settings, path)) if latest else None
    if total is not None:
        page = _last_page(total, per_page)
    items, has_next = await _issue_comment_page(settings, path, page, per_page, latest_total=total)
    rendered = _render_comments(out, items, max_body)
    return success(
        {
            "issue_number": issue_number,
            "page": page,
            "per_page": per_page,
            "has_next_page": has_next,
            "count": len(rendered),
            "comments": rendered,
        }
    )


def _comment_count(issue: dict[str, Any]) -> int:
    count = issue.get("comments")
    return max(0, count) if isinstance(count, int) else 0


def _last_page(total: int, per_page: int) -> int:
    return max(1, (total + per_page - 1) // per_page)


async def _issue_comment_page(
    settings: Settings, path: str, page: int, per_page: int, *, latest_total: int | None
) -> tuple[list[Any], bool]:
    async def get_page(number: int) -> tuple[list[Any], bool]:
        return await _request_list(
            settings, f"{path}/comments", params={"page": str(number), "per_page": str(per_page)}
        )

    if latest_total == 0:
        return [], False
    if latest_total is None or page == 1 or latest_total % per_page == 0:
        return await get_page(page)
    # A partial last page needs the tail of the preceding page to fill the window.
    previous, last = await asyncio.gather(get_page(page - 1), get_page(page), return_exceptions=True)
    if isinstance(previous, BaseException):
        raise previous
    if isinstance(last, BaseException):
        raise last
    return (previous[0] + last[0])[-per_page:], last[1]


def _render_comments(out: _Output, items: list[Any], max_body: int) -> list[Any]:
    return out.render_list(items, lambda raw: shaping.shape_comment(raw, max_body_chars=max_body))


async def _list_releases(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    page, per_page = _pagination(arguments, 10)
    max_body = _body_limit(arguments, "max_body_chars", 1000)
    out = _Output(arguments)
    items, has_next = await _request_list(
        settings,
        f"/repos/{repo}/releases",
        params={"page": str(page), "per_page": str(per_page)},
    )
    releases = out.render_list(items, lambda raw: shaping.shape_release(raw, max_body_chars=max_body))
    return success(
        {
            "page": page,
            "per_page": per_page,
            "has_next_page": has_next,
            "count": len(releases),
            "releases": releases,
        }
    )


async def _get_release(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    tag = optional_str(arguments, "tag")
    max_body = _body_limit(arguments, "max_body_chars", 8000)
    out = _Output(arguments)
    if tag:
        path = f"/repos/{repo}/releases/tags/{quote(_git_ref(tag, 'tag'), safe='')}"
    else:
        path = f"/repos/{repo}/releases/latest"
    data = await _request(settings, path)
    return success(
        out.render(data, lambda raw: shaping.shape_release_detail(raw, max_body_chars=max_body))
    )


async def _code_search(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    query = required_str(arguments, "query")
    repo = optional_str(arguments, "repo")
    if repo:
        _repo(repo)
    scope = optional_str(arguments, "scope", "langgenius") or "langgenius"
    language = optional_str(arguments, "language")
    path = optional_str(arguments, "path")
    visibility = (optional_str(arguments, "visibility", "all") or "all").lower()
    if visibility not in _VISIBILITIES:
        raise ValueError("visibility must be one of: all, public, private")
    limit = optional_int(arguments, "limit", 10, minimum=1, maximum=30)
    out = _Output(arguments)
    full_query = _code_query(query, scope=scope, language=language, path=path, repo=repo)
    if visibility != "all":
        full_query += f" is:{visibility}"
    probe_repo = repo or (scope if "/" in scope else "")
    blocked = _cached_search_denial(settings, probe_repo)
    if blocked is not None:
        return blocked
    try:
        data = await _request(
            settings,
            "/search/code",
            params={"q": full_query, "per_page": str(limit)},
            text_match=True,
        )
    except httpx.HTTPStatusError as e:
        explained = await _search_error_repo_access(e, settings, probe_repo, purpose="code")
        if explained is None:
            raise
        return explained
    raw_items = [item for item in data.get("items") or [] if isinstance(item, dict)]
    kept = [item for item in raw_items if _visibility_matches(item, visibility)]
    if out.raw:
        result: dict[str, Any] = dict(data)
        result["items"] = kept
    else:
        result = {
            "query": full_query,
            "total_count": data.get("total_count"),
            "incomplete_results": data.get("incomplete_results"),
            "items": [_code_item(item, out) for item in kept],
        }
    result["visibility"] = visibility
    if visibility != "all":
        result["filtered_out"] = len(raw_items) - len(kept)
        if result["filtered_out"]:
            result["filter_note"] = (
                f"{result['filtered_out']} of {len(raw_items)} returned results were hidden "
                f"by visibility={visibility}."
            )
    if probe_repo and not raw_items:
        result["repo_access"] = await _repo_access(settings, probe_repo, purpose="code")
    return success(result)


def _code_item(item: dict[str, Any], out: _Output) -> dict[str, Any]:
    if not out.fields:
        return shaping.shape_code_item(item)
    # Keep the visibility marker even when explicit fields are requested.
    selected = shaping.select_fields(item, out.fields)
    selected.setdefault("repository.full_name", shaping.pick(item, ["repository", "full_name"]))
    selected.setdefault("repository.private", shaping.pick(item, ["repository", "private"]))
    return selected


def _visibility_matches(item: dict[str, Any], visibility: str) -> bool:
    if visibility == "all":
        return True
    private = (item.get("repository") or {}).get("private")
    if not isinstance(private, bool):
        return False
    return private if visibility == "private" else not private


def _cached_search_denial(settings: Settings, repo: str) -> dict[str, Any] | None:
    state = github_http.current.get()
    access = state.get_repo_access(repo, settings.github_token) if state is not None and repo else None
    if access is None or access["accessible"] is not False:
        return None
    return {**_search_denial(repo, access), "cached": True}


def _search_denial(repo: str, access: dict[str, Any]) -> dict[str, Any]:
    message = (
        f"Repository {repo} cannot be searched: it does not exist or is not accessible to "
        f"the configured token (repository probe returned HTTP {access['http_status']})."
    )
    return {**failure("REPO_NOT_ACCESSIBLE", message), "repo_access": access}


async def _search_error_repo_access(
    error: httpx.HTTPStatusError, settings: Settings, repo: str, *, purpose: str
) -> dict[str, Any] | None:
    """Distinguish an inaccessible repo from an invalid GitHub search query."""
    if not repo or error.response.status_code != 422:
        return None
    access = await _repo_access(settings, repo, purpose=purpose)
    if access["accessible"] is not False:
        return None
    return _search_denial(repo, access)


async def _get_file(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    repo = _repo(required_str(arguments, "repo"))
    path = optional_str(arguments, "path").strip("/")
    if path and (".." in path.split("/") or any(c in path for c in "\0\r\n")):
        raise ValueError("path must be a repository-relative path")
    ref = optional_str(arguments, "ref")
    if ref:
        _git_ref(ref, "ref")
    max_chars = optional_int(arguments, "max_chars", 20000, minimum=1, maximum=200_000)
    start_line = _line_number(arguments, "start_line")
    end_line = _line_number(arguments, "end_line")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line must be >= start_line")
    params = {"ref": ref} if ref else None
    resp = await _get(settings, f"/repos/{repo}/contents/{quote(path)}", params=params)
    entry = resp.extensions.get("github_entry")
    if entry is not None and entry.file is not None:
        return _file_slice(entry.file, start_line, end_line, max_chars)
    data = resp.json()
    if isinstance(data, list):
        entries = [
            {"name": e.get("name"), "path": e.get("path"), "type": e.get("type"), "size": e.get("size"), "sha": e.get("sha")}
            for e in data
            if isinstance(e, dict)
        ]
        return success({"type": "dir", "path": path, "ref": ref or None, "entries": entries})
    if not isinstance(data, dict):
        raise RuntimeError("GitHub returned unexpected JSON")
    result: dict[str, Any] = {
        "type": data.get("type"),
        "path": data.get("path"),
        "ref": ref or None,
        "sha": data.get("sha"),
        "size": data.get("size"),
        "html_url": data.get("html_url"),
    }
    if data.get("type") == "file" and data.get("encoding") == "base64":
        import base64

        raw = base64.b64decode(data.get("content") or "")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            result["binary"] = True
            return success(result)
        # A single whole-file read only needs the HTTP cache. Build the
        # additional index on a repeated read or an explicit line range.
        if start_line is None and end_line is None and (entry is None or not entry.read_once):
            if entry is not None:
                entry.read_once = True
            result["total_lines"] = len(text.splitlines())
            return _file_result(result, text[:max_chars], len(text))
        # Index Unicode character offsets, including the sentinel after the last line.
        starts = array("I", accumulate(map(len, text.splitlines(keepends=True)), initial=0))
        file = github_http.IndexedFile(result, text, starts)
        state = github_http.current.get()
        if entry is not None and state is not None:
            state.attach_file(entry, file)
        return _file_slice(file, start_line, end_line, max_chars)
    elif data.get("type") == "file":
        result["note"] = "File too large for the contents API (over 1 MB); content not returned."
    return success(result)


def _file_slice(file: github_http.IndexedFile, start: int | None, end: int | None, limit: int) -> dict[str, Any]:
    total = len(file.starts) - 1
    first = start or 1
    left = file.starts[min(first - 1, total)]
    right = file.starts[min(end, total) if end is not None else total]
    content = file.text[left:min(right, left + limit)]
    result = {**file.metadata, "total_lines": total}
    if start is not None or end is not None:
        result["start_line"] = first
        result["end_line"] = first + len(content.splitlines()) - 1
    return _file_result(result, content, right - left)


def _file_result(result: dict[str, Any], content: str, length: int) -> dict[str, Any]:
    result["content"] = content
    if length > len(content):
        result["content_truncated"] = True
        result["content_chars"] = length
    return success(result)


def _line_number(arguments: dict[str, Any], name: str) -> int | None:
    value = arguments.get(name)
    if value is None:
        return None
    try:
        line = int(value)
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError(f"{name} must be an integer") from e
    if line < 1:
        raise ValueError(f"{name} must be >= 1")
    return line


async def _probe_repo_access(settings: Settings, repo: str) -> dict[str, Any]:
    try:
        data = await _request(settings, f"/repos/{repo}")
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status == 404:
            note = (
                "Repository not found or not visible to the configured token; zero results "
                "may mean no access rather than no matches."
            )
        elif status in (401, 403) and not github_http.rate_limited(e.response):
            note = "Token was rejected or lacks permission for this repository."
        else:
            return {
                "repo": repo,
                "accessible": None,
                "http_status": status,
                "note": "Repository probe failed temporarily; results are inconclusive.",
            }
        return {"repo": repo, "accessible": False, "http_status": status, "note": note}
    except Exception as e:  # noqa: BLE001 - optional diagnostics must not break search
        return {
            "repo": repo,
            "accessible": None,
            "http_status": None,
            "error": _describe_error(e),
            "note": "Repository probe failed; zero results are inconclusive.",
        }
    return {
        "repo": data.get("full_name") or repo,
        "accessible": True,
        "http_status": 200,
        **{
            key: data[key]
            for key in ("private", "visibility", "archived", "has_issues", "default_branch")
            if data.get(key) is not None
        },
    }


async def _repo_access(settings: Settings, repo: str, *, purpose: str) -> dict[str, Any]:
    """Explain a zero-result search using probe data shared by all search tools."""
    state = github_http.current.get()
    access = state.get_repo_access(repo, settings.github_token) if state is not None else None
    if access is None:
        access = await _probe_repo_access(settings, repo)
        if state is not None and access["http_status"] in (200, 403, 404) and access["accessible"] is not None:
            state.store_repo_access(repo, settings.github_token, access)
    if access["accessible"] is not True:
        return access
    has_issues = access.get("has_issues")
    if purpose == "issue":
        access["issues_enabled"] = has_issues
        if has_issues is False:
            access["note"] = (
                "Issues are disabled for this repository; zero results do not mean the "
                "problem was never reported elsewhere."
            )
        else:
            access["note"] = "Repository is accessible and issues are enabled; no issue matched."
    elif purpose == "code":
        access["note"] = (
            "Repository is accessible; no indexed match. GitHub code search only covers the "
            "default branch and skips large or vendored files."
        )
    else:
        access["note"] = "Repository is accessible; no pull request matched."
    if access.get("archived"):
        access["note"] += " Repository is archived."
    return access


def _describe_error(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    return f"{type(e).__name__}: {str(e)[:200]}"


async def _get(
    settings: Settings,
    path: str,
    *,
    params: dict[str, str] | None = None,
    text_match: bool = False,
) -> httpx.Response:
    return await github_http.get(
        path, token=settings.github_token, timeout=settings.github_timeout_seconds, transport=_TRANSPORT,
        accept=github_http.TEXT_MATCH_ACCEPT if text_match else github_http.DEFAULT_ACCEPT, params=params,
    )


async def _request(
    settings: Settings,
    path: str,
    *,
    params: dict[str, str] | None = None,
    text_match: bool = False,
) -> dict[str, Any]:
    return _decode_object(await _get(settings, path, params=params, text_match=text_match))


def _decode_object(response: httpx.Response) -> dict[str, Any]:
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError("GitHub returned non-object JSON")
    return data


async def _request_list(
    settings: Settings,
    path: str,
    *,
    params: dict[str, str] | None = None,
) -> tuple[list[Any], bool]:
    """GET a paginated list endpoint; returns (items, has_next_page)."""
    resp = await _get(settings, path, params=params)
    data = resp.json()
    if not isinstance(data, list):
        raise RuntimeError("GitHub returned non-list JSON")
    return data, "next" in resp.links


def _pagination(arguments: dict[str, Any], default_per_page: int) -> tuple[int, int]:
    page = optional_int(arguments, "page", 1, minimum=1, maximum=1000)
    per_page = optional_int(arguments, "per_page", default_per_page, minimum=1, maximum=100)
    return page, per_page


def _body_limit(arguments: dict[str, Any], name: str, default: int) -> int:
    return optional_int(arguments, name, default, minimum=0, maximum=100_000)


def _repo(value: str) -> str:
    if not _REPO_RE.fullmatch(value):
        raise ValueError("repo must be owner/repo")
    return value


def _git_ref(value: str, name: str) -> str:
    if not _GIT_REF_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"{name} must be a branch, tag or commit SHA")
    return value


def _code_query(query: str, *, scope: str, language: str, path: str, repo: str = "") -> str:
    if repo:
        qualifier = f"repo:{_repo(repo)}"
    elif "/" in scope:
        _repo(scope)
        qualifier = f"repo:{scope}"
    else:
        if not _ORG_RE.fullmatch(scope):
            raise ValueError("scope must be an org or owner/repo")
        qualifier = f"org:{scope}"
    parts = [query, qualifier]
    if language:
        if not _ORG_RE.fullmatch(language):
            raise ValueError("language contains invalid characters")
        parts.append(f"language:{language}")
    if path:
        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError("path must be a repository-relative path")
        parts.append(f"path:{path}")
    return " ".join(parts)


_HANDLERS: dict[str, Callable[[dict[str, Any], Settings], Awaitable[dict[str, Any]]]] = {
    "github_search_prs": _search_prs,
    "github_get_pr": _get_pr,
    "github_get_pr_files": _get_pr_files,
    "github_list_pr_reviews": _list_pr_reviews,
    "github_list_pr_commits": _list_pr_commits,
    "github_compare": _compare,
    "github_search_issues": _search_issues,
    "github_get_issue": _get_issue,
    "github_list_issue_comments": _list_issue_comments,
    "github_list_releases": _list_releases,
    "github_get_release": _get_release,
    "github_code_search": _code_search,
    "github_get_file": _get_file,
    **write_tools.HANDLERS,
}

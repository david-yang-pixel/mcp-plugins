from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient

from source_mcp import git_ops, runtime
from source_mcp.errors import SourceError
from source_mcp.settings import Settings


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ("git", *args), cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_origin(path: Path, commits: int = 3) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git("config", "user.email", "test@example.com", cwd=path)
    _git("config", "user.name", "Test User", cwd=path)
    for number in range(commits):
        (path / "file.txt").write_text(f"v{number}\n", encoding="utf-8")
        _git("add", ".", cwd=path)
        _git("commit", "-q", "-m", f"c{number}", cwd=path)
    return path


@pytest.fixture
def env(monkeypatch, tmp_path: Path) -> dict[str, Any]:
    origin = _make_origin(tmp_path / "origin")
    base = tmp_path / "repos"
    base.mkdir()
    _git("clone", "-q", "--depth=1", origin.as_uri(), str(base / "dify"), cwd=tmp_path)
    monkeypatch.setenv("SOURCE_MCP_API_KEY", "x" * 32)
    monkeypatch.setenv("SOURCE_MCP_REPOS_BASE_DIR", str(base))
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify,other,missing")
    monkeypatch.setenv(
        "SOURCE_MCP_REPO_URLS",
        json.dumps(
            {
                "dify": origin.as_uri(),
                "other": origin.as_uri(),
                "missing": (tmp_path / "does-not-exist").as_uri(),
            }
        ),
    )
    monkeypatch.setenv("SOURCE_MCP_RUNTIME_REF_OVERRIDES", '{"dify":"HEAD","other":"HEAD"}')
    monkeypatch.delenv("SOURCE_MCP_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SOURCE_MCP_FULL_HISTORY_REPOS", raising=False)
    return {"origin": origin, "base": base, "tmp": tmp_path}


def _call(client: TestClient, name: str, **arguments: Any) -> dict[str, Any]:
    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + "x" * 32},
        json={
            "jsonrpc": "2.0",
            "id": name,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    return response.json()["result"]["structuredContent"]


def _client() -> TestClient:
    from source_mcp.app import create_app
    from source_mcp.settings import get_settings

    get_settings.cache_clear()

    return TestClient(create_app())


def _shallow(path: Path) -> bool:
    return _git("rev-parse", "--is-shallow-repository", cwd=path) == "true"


def test_refresh_isolates_failing_repo(env):
    payload = _call(_client(), "refresh_repos")

    assert payload["success"] is True
    by_repo = {item["repo"]: item for item in payload["data"]}
    assert by_repo["dify"]["ok"] is True
    assert by_repo["other"]["ok"] is True
    assert by_repo["other"]["message"] == "cloned"
    assert by_repo["missing"]["ok"] is False
    assert by_repo["missing"]["code"] == "GIT_CLONE_FAILED"
    assert not (env["base"] / "missing").exists()


def test_refresh_single_failing_repo_still_errors(env):
    payload = _call(_client(), "refresh_repos", repos=["missing"])

    assert payload["success"] is False
    assert payload["code"] == "GIT_CLONE_FAILED"


def test_refresh_unknown_repo_in_list_is_reported_per_repo(env):
    payload = _call(_client(), "refresh_repos", repos=["dify", "rbac"])

    by_repo = {item["repo"]: item for item in payload["data"]}
    assert by_repo["dify"]["ok"] is True
    assert by_repo["rbac"]["code"] == "UNKNOWN_REPO"
    assert "Configured repos: dify, other, missing" in by_repo["rbac"]["error"]


def test_refresh_rejects_oversized_list_before_dispatch(env, monkeypatch):
    from source_mcp import app

    async def unexpected(*_args, **_kwargs):
        pytest.fail("oversized repo list reached refresh dispatch")

    monkeypatch.setattr(app, "refresh_repos", unexpected)
    monkeypatch.setattr(git_ops, "_run_repo_tasks", unexpected)
    client = _client()
    listed = client.post(
        "/mcp", headers={"Authorization": "Bearer " + "x" * 32},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ).json()["result"]["tools"]
    refresh_tool = next(tool for tool in listed if tool["name"] == "refresh_repos")
    assert refresh_tool["inputSchema"]["properties"]["repos"]["maxItems"] == 64

    repos = ["dify"] * 65
    payload = _call(client, "refresh_repos", repos=repos)
    assert payload["code"] == "BAD_ARGUMENT"
    assert payload["error"] == "repos accepts at most 64 items"

    with pytest.raises(SourceError, match="repos accepts at most 64 items") as error:
        anyio.run(git_ops.refresh_repos, Settings(_env_file=None), repos)
    assert error.value.code == "BAD_ARGUMENT"


def test_refresh_deduplicates_repos_in_request_order(env, monkeypatch):
    refreshed = []

    async def refresh(repo, _settings):
        refreshed.append(repo)
        return {"repo": repo}

    monkeypatch.setattr(git_ops, "refresh_repo", refresh)
    payload = _call(_client(), "refresh_repos", repos=["other", "dify", "other"] + ["dify"] * 61)

    assert payload["success"] is True
    assert [item["repo"] for item in payload["data"]] == ["other", "dify"]
    assert refreshed == ["other", "dify"]


def test_repo_status_isolates_broken_repo(env):
    broken = env["base"] / "other"
    broken.mkdir()
    (broken / "HEAD").write_text("garbage\n", encoding="utf-8")

    payload = _call(_client(), "repo_status", detail=True)

    assert payload["success"] is True
    by_repo = {item["repo"]: item for item in payload["data"]}
    assert by_repo["dify"]["cloned"] is True
    assert by_repo["other"]["ok"] is False
    assert by_repo["other"]["error"]
    assert by_repo["missing"]["cloned"] is False
    assert by_repo["missing"]["full_history"] is True

    summary = {item["repo"]: item for item in _call(_client(), "repo_status")["data"]}
    assert summary["other"]["last_error"].startswith(by_repo["other"]["code"] + ": ")
    assert summary["missing"]["commit"] is None


_SUMMARY_FIELDS = {"repo", "commit", "default_branch_committed_at", "stale", "shallow", "last_error"}


def test_repo_status_defaults_to_compact_summary(env):
    git_ops._BACKGROUND_STATE["dify"] = {"last_error": "fetch failed: boom"}

    payload = _call(_client(), "repo_status")

    assert payload["success"] is True
    assert [item["repo"] for item in payload["data"]] == ["dify", "other", "missing"]
    for item in payload["data"]:
        assert set(item) == _SUMMARY_FIELDS
    dify = payload["data"][0]
    assert dify["commit"] == _git("rev-parse", "HEAD", cwd=env["origin"])
    assert dify["default_branch_committed_at"]
    assert dify["shallow"] is True
    assert dify["stale"] is None  # background refresh disabled in tests
    assert dify["last_error"] == "fetch failed: boom"


def test_repo_status_detail_returns_full_entries(env):
    detail = _call(_client(), "repo_status", detail=True)["data"]
    dify = next(item for item in detail if item["repo"] == "dify")

    assert _SUMMARY_FIELDS - {"last_error"} < set(dify)
    for field in ("path", "cloned", "head_commit", "last_fetch_at_iso", "tag_count"):
        assert field in dify
    assert "last_error" in dify["background_refresh"]


def test_repo_status_single_repo_summary_and_detail(env):
    client = _client()

    summary = _call(client, "repo_status", repo="dify")["data"]
    detail = _call(client, "repo_status", repo="dify", detail=True)["data"]

    assert set(summary) == _SUMMARY_FIELDS
    assert summary["commit"] == detail["commit"]
    assert detail["cloned"] is True and "fetch_refspecs" in detail


def test_repo_status_rejects_non_boolean_detail(env):
    payload = _call(_client(), "repo_status", detail="yes")

    assert payload["success"] is False
    assert payload["code"] == "BAD_ARGUMENT"


def test_new_clone_respects_full_history_setting(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify,other")
    _call(_client(), "refresh_repos", repos=["other"])

    assert _shallow(env["base"] / "other") is True
    status = {item["repo"]: item for item in _call(_client(), "repo_status", detail=True)["data"]}
    assert status["other"]["full_history"] is False
    assert status["dify"]["full_history"] is True

    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "*")
    full = env["base"] / "full"
    monkeypatch.setenv("SOURCE_MCP_REPOS", "full")
    monkeypatch.setenv("SOURCE_MCP_REPO_URLS", json.dumps({"full": env["origin"].as_uri()}))
    _call(_client(), "refresh_repos", repos=["full"])
    assert _shallow(full) is False


def test_settings_full_history_parsing(monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "dify, saas-deploy")
    settings = Settings(_env_file=None)
    assert settings.is_full_history_repo("dify") is True
    assert settings.is_full_history_repo("saas-deploy") is True
    assert settings.is_full_history_repo("dify-helm") is False
    monkeypatch.delenv("SOURCE_MCP_FULL_HISTORY_REPOS")
    assert Settings(_env_file=None).is_full_history_repo("anything") is True


def test_background_refresh_unshallows_full_history_repo(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "3600")
    settings = Settings(_env_file=None)
    path = env["base"] / "dify"
    assert _shallow(path) is True

    result = anyio.run(git_ops.background_refresh_repo, "dify", settings)

    assert result["error"] is None
    # `clone --depth=1` of main already fetches exactly the default branch.
    assert result["actions"] == ["fetched", "unshallowed"]
    assert _shallow(path) is False
    assert len(_git("log", "--oneline", "HEAD", cwd=path).splitlines()) == 3

    status = anyio.run(git_ops.status_for_repo, "dify", settings)
    assert status["stale"] is False
    assert status["stale_after_seconds"] == 7200
    assert status["background_refresh"]["enabled"] is True
    assert status["background_refresh"]["last_error"] is None
    assert status["background_refresh"]["last_success_at"]

    # Fetched within SOURCE_MCP_FETCH_TTL_SECONDS: nothing to do on the next run.
    again = anyio.run(git_ops.background_refresh_repo, "dify", settings)
    assert again["actions"] == ["fresh"]


def test_background_refresh_keeps_non_full_history_repo_shallow(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "other")
    settings = Settings(_env_file=None)

    result = anyio.run(git_ops.background_refresh_repo, "dify", settings)

    assert result["actions"] == ["fetched"]
    assert _shallow(env["base"] / "dify") is True


def test_background_refresh_isolates_errors(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "3600")
    settings = Settings(_env_file=None)

    results = anyio.run(git_ops.background_refresh_all, settings)

    by_repo = {item["repo"]: item for item in results}
    assert by_repo["dify"]["error"] is None
    assert by_repo["other"]["actions"] == ["cloned"]
    assert "missing" in by_repo["missing"]["error"]
    status = anyio.run(git_ops.status_for_repo, "missing", settings)
    assert status["cloned"] is False
    assert status["background_refresh"]["last_error"]
    assert status["background_refresh"]["last_error_at"]


def test_repo_status_marks_stale_fetch(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "3600")
    settings = Settings(_env_file=None)
    fetch_head = env["base"] / "dify" / ".git" / "FETCH_HEAD"
    fetch_head.write_text("", encoding="utf-8")
    old = time.time() - 3 * 3600
    os.utime(fetch_head, (old, old))

    status = anyio.run(git_ops.status_for_repo, "dify", settings)

    assert status["stale"] is True
    assert status["last_fetch_at_iso"].endswith("Z")


def test_repo_status_stale_is_null_when_background_disabled(env):
    settings = Settings(_env_file=None)

    status = anyio.run(git_ops.status_for_repo, "dify", settings)

    assert status["stale"] is None
    assert status["background_refresh"]["enabled"] is False


def test_background_loop_disabled_returns_immediately(monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "0")

    async def run() -> None:
        await asyncio.wait_for(git_ops.background_refresh_loop(Settings(_env_file=None)), 1)

    anyio.run(run)


def test_background_loop_survives_failing_run(monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "3600")
    calls: list[int] = []

    async def failing_run(_settings: Settings) -> list[dict[str, Any]]:
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(git_ops, "background_refresh_all", failing_run)

    async def run() -> None:
        task = asyncio.create_task(
            git_ops.background_refresh_loop(Settings(_env_file=None), initial_delay=0)
        )
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.01)
        assert not task.done()  # the error was swallowed and the loop is sleeping
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    anyio.run(run)
    assert calls == [1]


def test_lifespan_starts_and_stops_background_loop(env, monkeypatch):
    from source_mcp import app as app_module

    events: list[str] = []

    async def fake_loop(settings: Settings) -> None:
        events.append(f"start:{settings.background_refresh_seconds}")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("stop")

    monkeypatch.setattr(app_module, "background_refresh_loop", fake_loop)
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "120")
    with TestClient(app_module.create_app()) as client:
        assert client.get("/health").json()["background_refresh_seconds"] == 120
    assert events == ["start:120", "stop"]

    events.clear()
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "0")
    from source_mcp.settings import get_settings

    get_settings.cache_clear()
    with TestClient(app_module.create_app()):
        pass
    assert events == []


def test_single_branch_clone_gets_origin_main_updated(env, monkeypatch, tmp_path):
    """Regression: a clone made on a hotfix branch never updated origin/main."""
    origin = env["origin"]
    _git("checkout", "-q", "-b", "hotfix/1.15.0-fix.17", cwd=origin)
    _git("checkout", "-q", "-b", "feature/unrelated", cwd=origin)
    _git("checkout", "-q", "main", cwd=origin)
    single = env["base"] / "other"
    _git(
        "clone", "-q", "--single-branch", "--branch", "hotfix/1.15.0-fix.17",
        origin.as_uri(), str(single), cwd=tmp_path,
    )
    # A stale local main left behind by an old on-demand fetch.
    _git("branch", "main", "HEAD", cwd=single)
    for number in range(2):
        (origin / "file.txt").write_text(f"main {number}\n", encoding="utf-8")
        _git("commit", "-qam", f"main {number}", cwd=origin)
    tip = _git("rev-parse", "main", cwd=origin)
    monkeypatch.setenv("SOURCE_MCP_REPOS", "other")
    settings = Settings(_env_file=None)

    before = anyio.run(git_ops.status_for_repo, "other", settings)
    assert before["fetch_refspec_ok"] is False

    result = anyio.run(git_ops.background_refresh_repo, "other", settings)

    assert result["error"] is None
    assert result["actions"][:2] == ["refspec-repaired", "fetched"]
    assert _git("rev-parse", "refs/remotes/origin/main", cwd=single) == tip
    status = anyio.run(git_ops.status_for_repo, "other", settings)
    assert status["fetch_refspec_ok"] is True
    # Only the default branch is fetched, not every branch of the repo.
    assert status["fetch_refspecs"] == ["+refs/heads/main:refs/remotes/origin/main"]
    assert "origin/feature/unrelated" not in _git("branch", "-r", cwd=single)
    assert status["commit"] == tip  # default branch, not the checked-out hotfix HEAD
    assert status["head_ref"] == "hotfix/1.15.0-fix.17"
    assert status["head_commit"] != tip
    assert status["default_branch_committed_at"]
    assert status["last_fetch_kind"] == "full"
    # A bare branch name resolves to the fetched remote-tracking branch, not the
    # stale local refs/heads/main.
    assert anyio.run(git_ops.rev_parse, "other", "main", settings) == tip


def test_default_branch_compares_sha_and_coalesces_fetch(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    settings = Settings(_env_file=None)
    origin = env["origin"]
    calls = []
    original = git_ops.run_git

    async def record(path, *args, **kwargs):
        if args[0] in ("ls-remote", "fetch"):
            assert git_ops._repo_lock("dify").locked()
            calls.append(args)
        return await original(path, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", record)
    first = anyio.run(git_ops.rev_parse, "dify", "main", settings)
    assert calls == [("ls-remote", "--exit-code", "origin", "refs/heads/main")]
    tip = _advance_branch(origin, "main", "main moved\n")
    assert first != tip
    assert anyio.run(git_ops.rev_parse, "dify", "origin/main", settings) == first
    assert len(calls) == 1

    key = (str(env["base"] / "dify"), "main")
    monkeypatch.setitem(git_ops._BRANCH_CHECKED_AT, key, time.monotonic() - 181)

    async def read_new_tip():
        return await asyncio.gather(*(
            git_ops.rev_parse("dify", "origin/main", settings) for _ in range(5)
        ))

    assert anyio.run(read_new_tip) == [tip] * 5
    assert [args[0] for args in calls] == ["ls-remote", "ls-remote", "fetch"]
    assert calls[-1][-1] == "+refs/heads/main:refs/remotes/origin/main"
    assert "--no-tags" in calls[-1]


def test_failed_branch_fetch_keeps_local_commit_and_uses_short_backoff(env, monkeypatch):
    settings = Settings(_env_file=None)
    path = env["base"] / "dify"
    previous = _git("rev-parse", "HEAD", cwd=path)
    tip = _advance_branch(env["origin"], "main", "updated\n")
    original = git_ops.run_git
    attempts = []

    async def fail_once(cwd, *args, **kwargs):
        if args[0] == "fetch":
            attempts.append(args)
            if len(attempts) == 1:
                return 128, "", "synthetic fetch failure"
        return await original(cwd, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", fail_once)
    key = (str(path), "main")
    assert anyio.run(git_ops.rev_parse, "dify", "main", settings) == previous
    assert anyio.run(git_ops.rev_parse, "dify", "main", settings) == previous
    assert len(attempts) == 1
    assert key not in git_ops._BRANCH_FETCHED_AT
    monkeypatch.setitem(git_ops._BRANCH_RETRY_AT, key, time.monotonic() - 1)
    assert anyio.run(git_ops.rev_parse, "dify", "main", settings) == tip
    assert len(attempts) == 2
    assert key in git_ops._BRANCH_FETCHED_AT


def test_runtime_git_candidates_try_all_local_before_batching_remote_refs(env, monkeypatch):
    settings = Settings(_env_file=None)
    path = env["base"] / "dify"
    _git("tag", "local-release", cwd=path)
    _git("tag", "remote-release", cwd=env["origin"])
    calls = []
    original = git_ops.run_git

    async def record(path, *args, **kwargs):
        if args[0] in ("ls-remote", "fetch"):
            assert git_ops._repo_lock("dify").locked()
            calls.append(args)
        return await original(path, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", record)
    local, _, _ = anyio.run(
        git_ops.resolve_ref_candidates, "dify", ["remote-release", "local-release"], settings
    )
    assert local == "local-release"
    assert not calls

    remote, _, _ = anyio.run(
        git_ops.resolve_ref_candidates, "dify", ["not-found", "remote-release"], settings
    )
    assert remote == "remote-release"
    assert [args[0] for args in calls] == ["ls-remote", "fetch"]
    assert set(calls[0][3:]) == {
        "refs/heads/not-found", "refs/tags/not-found", "refs/heads/remote-release", "refs/tags/remote-release"
    }


def test_runtime_hotfix_branch_refreshes_after_cache_and_fetch_ttls(monkeypatch, tmp_path):
    source = _make_origin(tmp_path / "source")
    branch = "hotfix/1.18.0-fix.4"
    tag = "1.18.0"
    _git("branch", branch, cwd=source)
    _git("tag", tag, cwd=source)
    origin = tmp_path / "origin.git"
    base = tmp_path / "repos"
    base.mkdir()
    path = base / "dify"
    _git("clone", "-q", "--bare", str(source), str(origin), cwd=tmp_path)
    _git("clone", "-q", "--single-branch", origin.as_uri(), str(path), cwd=tmp_path)
    _git("branch", branch, cwd=path)  # Only a local head exists before the first resolution.
    first = _git("rev-parse", "HEAD", cwd=path)
    settings = Settings(
        _env_file=None, SOURCE_MCP_REPOS="dify", SOURCE_MCP_REPOS_BASE_DIR=str(base),
        SOURCE_MCP_REPO_URLS=json.dumps({"dify": origin.as_uri()}), SOURCE_MCP_GITHUB_TOKEN="",
        SOURCE_MCP_FETCH_ALL_BRANCHES=False, SOURCE_MCP_FETCH_TTL_SECONDS=60,
        SOURCE_MCP_RUNTIME_CACHE_TTL_SECONDS=10, SOURCE_MCP_RUNTIME_REF_OVERRIDES="{}",
    )
    now = 100
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(git_ops, "time", clock)
    monkeypatch.setattr(runtime, "time", clock)

    calls = []
    original = git_ops.run_git

    async def record(cwd, *args, **kwargs):
        if args[0] in ("ls-remote", "fetch"):
            calls.append(args[0])
        return await original(cwd, *args, **kwargs)

    async def runtime_image(*_args):
        return "dify-api", {"image_tag": "hotfix-1.18.0-fix.4"}, False

    async def resolve():
        return await runtime.resolve_runtime_ref(repo="dify", deployment="dify-api", settings=settings)

    monkeypatch.setattr(git_ops, "run_git", record)
    monkeypatch.setattr(runtime, "_first_runtime_image", runtime_image)
    with runtime.use_runtime_cache(runtime.RuntimeCache()):
        initial = anyio.run(resolve)
        assert (initial["ref"], initial["commit"]) == (branch, first)
        assert calls == ["ls-remote", "fetch"]
        calls.clear()

        moved = _advance_branch(source, branch, "hotfix moved\n")
        _git("push", "-q", origin.as_uri(), branch, cwd=source)
        now += 11  # The runtime cache has expired, but the branch fetch TTL has not.
        assert anyio.run(resolve)["commit"] == first
        assert not calls

        now += 50
        for ref in (tag, first):
            assert anyio.run(
                git_ops.resolve_ref_candidates, "dify", ["missing-ref", ref], settings
            ) == (ref, first, "")
        assert not calls

        assert anyio.run(resolve)["commit"] == moved
        assert calls == ["ls-remote", "fetch"]


def test_repo_status_summary_skips_details(env, monkeypatch):
    settings = Settings(_env_file=None)
    original = git_ops.run_git

    async def record(path, *args, **kwargs):
        assert args[0] in ("symbolic-ref", "log")
        return await original(path, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", record)
    data = anyio.run(lambda: git_ops.status_for_repo("dify", settings, detail=False))
    assert data["commit"] == _git("rev-parse", "HEAD", cwd=env["origin"])
    assert data["shallow"] is True
    assert "tag_count" not in data


@pytest.mark.parametrize("operation", ["background_refresh_all", "refresh_repos", "status_for_repos"])
def test_multi_repo_maintenance_uses_bounded_concurrency(monkeypatch, operation):
    settings = Settings(SOURCE_MCP_REPOS="a,b,c,d,e")
    running = 0
    peak = 0

    async def repo_operation(repo, _settings, **_kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return {"repo": repo}

    for name in ("background_refresh_repo", "refresh_repo", "status_for_repo"):
        monkeypatch.setattr(git_ops, name, repo_operation)
    result = anyio.run(getattr(git_ops, operation), settings)
    assert [entry["repo"] for entry in result] == settings.repo_names
    assert peak == 3


def test_single_ref_fetch_does_not_make_background_refresh_skip(env, monkeypatch):
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "other")
    settings = Settings(_env_file=None)
    path = env["base"] / "dify"
    # On-demand fetches of one ref rewrite FETCH_HEAD; that is not a full fetch.
    (path / ".git" / "FETCH_HEAD").write_text("", encoding="utf-8")
    anyio.run(git_ops._configure_origin, path, "dify", settings)

    result = anyio.run(git_ops.background_refresh_repo, "dify", settings)

    assert "fetched" in result["actions"]
    assert "fresh" not in result["actions"]


def test_on_demand_branch_is_refreshed_on_use_after_ttl(env, monkeypatch):
    origin = env["origin"]
    _git("checkout", "-q", "-b", "hotfix/1.18.0-fix.4", cwd=origin)
    _git("checkout", "-q", "main", cwd=origin)
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_FETCH_TTL_SECONDS", "0")
    settings = Settings(_env_file=None)
    git_ops._BRANCH_FETCHED_AT.clear()

    first = anyio.run(git_ops.rev_parse, "dify", "hotfix/1.18.0-fix.4", settings)
    _git("checkout", "-q", "hotfix/1.18.0-fix.4", cwd=origin)
    (origin / "file.txt").write_text("hotfix moved\n", encoding="utf-8")
    _git("commit", "-qam", "hotfix moved", cwd=origin)
    _git("checkout", "-q", "main", cwd=origin)
    moved = _git("rev-parse", "hotfix/1.18.0-fix.4", cwd=origin)

    second = anyio.run(git_ops.rev_parse, "dify", "hotfix/1.18.0-fix.4", settings)

    assert first != moved
    assert second == moved
    path = env["base"] / "dify"
    # Fetched into the remote-tracking namespace, not a local branch.
    assert _git("rev-parse", "refs/remotes/origin/hotfix/1.18.0-fix.4", cwd=path) == moved


def _advance_branch(origin: Path, branch: str, text: str) -> str:
    _git("checkout", "-q", branch, cwd=origin)
    (origin / "file.txt").write_text(text, encoding="utf-8")
    _git("commit", "-qam", text.strip(), cwd=origin)
    _git("checkout", "-q", "main", cwd=origin)
    return _git("rev-parse", branch, cwd=origin)


def test_refresh_repos_refs_finds_branch_in_remote_tracking_namespace(env, monkeypatch):
    """Bugbot: refresh_repos refs=[branch] reported not_found after a successful fetch."""
    origin = env["origin"]
    _git("branch", "hotfix/1.18.0-fix.4", "main", cwd=origin)
    tip = _advance_branch(origin, "hotfix/1.18.0-fix.4", "hotfix\n")
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    settings = Settings(_env_file=None)

    result = anyio.run(
        lambda: git_ops.refresh_repos(settings, repos=["dify"], refs=["hotfix/1.18.0-fix.4"])
    )

    ref_result = result[0]["refs"][0]
    assert ref_result["status"] == "fetched"
    assert ref_result["commit"] == tip

    moved = _advance_branch(origin, "hotfix/1.18.0-fix.4", "hotfix again\n")
    again = anyio.run(
        lambda: git_ops.refresh_repos(settings, repos=["dify"], refs=["hotfix/1.18.0-fix.4"])
    )
    assert again[0]["refs"][0]["status"] == "refreshed"
    assert again[0]["refs"][0]["commit"] == moved


def test_stale_local_branch_without_remote_tracking_ref_is_refetched(env, monkeypatch):
    """Bugbot: a leftover refs/heads/<branch> hid the remote and skipped the refresh."""
    origin = env["origin"]
    path = env["base"] / "dify"
    _git("branch", "hotfix/1.17.0-fix.1", "main", cwd=origin)
    # What the old on-demand fetch left behind: a local branch, no origin/ ref.
    _git("fetch", "-q", "origin", "+refs/heads/hotfix/1.17.0-fix.1:refs/heads/hotfix/1.17.0-fix.1", cwd=path)
    stale = _git("rev-parse", "refs/heads/hotfix/1.17.0-fix.1", cwd=path)
    tip = _advance_branch(origin, "hotfix/1.17.0-fix.1", "newer\n")
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    settings = Settings(_env_file=None)
    git_ops._BRANCH_FETCHED_AT.clear()

    resolved = anyio.run(git_ops.rev_parse, "dify", "hotfix/1.17.0-fix.1", settings)

    assert stale != tip
    assert resolved == tip
    assert _git("rev-parse", "refs/remotes/origin/hotfix/1.17.0-fix.1", cwd=path) == tip


def test_local_branch_is_used_when_origin_is_unreachable(env, monkeypatch, tmp_path):
    path = env["base"] / "dify"
    _git("branch", "local-only", "HEAD", cwd=path)
    local = _git("rev-parse", "local-only", cwd=path)
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_REPO_URLS", json.dumps({"dify": (tmp_path / "gone").as_uri()}))
    settings = Settings(_env_file=None)
    git_ops._BRANCH_FETCHED_AT.clear()

    assert anyio.run(git_ops.rev_parse, "dify", "local-only", settings) == local


def test_leftover_branch_gone_upstream_is_not_refetched_within_ttl(env, monkeypatch):
    """Bugbot: every read of a leftover local branch missing upstream ran ls-remote."""
    path = env["base"] / "dify"
    _git("branch", "deleted-upstream", "HEAD", cwd=path)
    local = _git("rev-parse", "deleted-upstream", cwd=path)
    monkeypatch.setenv("SOURCE_MCP_REPOS", "dify")
    monkeypatch.setenv("SOURCE_MCP_FETCH_TTL_SECONDS", "900")
    settings = Settings(_env_file=None)
    git_ops._BRANCH_FETCHED_AT.clear()
    lookups: list[tuple[str, ...]] = []
    real_run_git = git_ops.run_git

    async def counting_run_git(cwd: Path, *args: str, **kwargs: Any):
        if args and args[0] == "ls-remote" and "--symref" not in args:
            lookups.append(args)
        return await real_run_git(cwd, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", counting_run_git)

    first = anyio.run(git_ops.rev_parse, "dify", "deleted-upstream", settings)
    second = anyio.run(git_ops.rev_parse, "dify", "deleted-upstream", settings)

    assert first == second == local
    assert len(lookups) == 1  # one lookup per TTL, not one or two per read


def test_background_clone_fetches_only_default_branch_and_is_fresh(env, monkeypatch):
    # Full-history clones run without --depth, so plain `git clone` would fetch
    # every branch and leave the all-branches refspec and no fetch marker behind.
    _git("checkout", "-q", "-b", "feature/x", cwd=env["origin"])
    (env["origin"] / "file.txt").write_text("release\n", encoding="utf-8")
    _git("commit", "-q", "-am", "release", cwd=env["origin"])
    _git("tag", "1.0.5", cwd=env["origin"])  # only reachable from feature/x
    _git("checkout", "-q", "main", cwd=env["origin"])
    monkeypatch.setenv("SOURCE_MCP_FULL_HISTORY_REPOS", "*")
    monkeypatch.setenv("SOURCE_MCP_REPOS", "fresh")
    monkeypatch.setenv("SOURCE_MCP_REPO_URLS", json.dumps({"fresh": env["origin"].as_uri()}))
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "3600")
    settings = Settings(_env_file=None)
    path = env["base"] / "fresh"

    result = anyio.run(git_ops.background_refresh_repo, "fresh", settings)

    assert result["actions"] == ["cloned"]
    assert result["error"] is None
    status = anyio.run(git_ops.status_for_repo, "fresh", settings)
    assert status["fetch_refspecs"] == ["+refs/heads/main:refs/remotes/origin/main"]
    assert status["fetch_refspec_ok"] is True
    assert status["stale"] is False
    assert status["last_fetch_kind"] == "full"
    assert status["tag_count"] == 1
    assert status["shallow"] is False
    remote_branches = _git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/", cwd=path)
    assert "refs/remotes/origin/feature/x" not in remote_branches.split()
    assert _git("rev-parse", "--verify", "-q", "1.0.5^{commit}", cwd=path)

    # The next cycle within the TTL has nothing to do.
    again = anyio.run(git_ops.background_refresh_repo, "fresh", settings)
    assert again["actions"] == ["fresh"]

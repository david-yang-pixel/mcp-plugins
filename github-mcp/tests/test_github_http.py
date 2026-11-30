from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from github_mcp import github_http, tools
from github_mcp.app import create_app
from github_mcp.settings import get_settings


SETTINGS = SimpleNamespace(github_token="synthetic-read-token", github_timeout_seconds=5)
REPO = "o/r"
RELEASES = f"/repos/{REPO}/releases"


def test_lifespan_reuses_one_client_for_read_and_write(monkeypatch):
    requests = []
    clients = []
    original_client = httpx.AsyncClient

    def upstream(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 3})
        return httpx.Response(200, json=[], headers={"set-cookie": "session=synthetic; Path=/"})

    def build_client(**kwargs):
        client = original_client(transport=httpx.MockTransport(upstream), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", build_client)
    settings = SimpleNamespace(
        github_api_key="read-key", github_write_api_key="write-key", write_active=True,
        github_token="read-token", github_write_token="write-token", github_timeout_seconds=5,
        github_write_owners="o", github_upstream_repos="", github_write_rate_per_hour=30,
    )
    monkeypatch.setattr(tools.write_tools, "_WRITE_TIMES", tools.write_tools._WRITE_TIMES.copy())
    tools.write_tools.reset_rate_limit()
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        def call(name, arguments, key):
            response = client.post(
                "/mcp", headers={"Authorization": f"Bearer {key}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": {"repo": REPO, **arguments}}},
            )
            assert response.json()["result"]["structuredContent"]["success"] is True

        call("github_list_releases", {}, "read-key")
        call("github_list_releases", {}, "read-key")
        call("github_add_comment", {"issue_number": 7, "body": "test"}, "write-key")
        assert len(clients) == 1 and not clients[0].is_closed
    assert clients[0].is_closed
    assert [r.headers["Authorization"] for r in requests] == ["Bearer read-token", "Bearer write-token"]
    assert all("cookie" not in r.headers for r in requests)


def test_cache_normalizes_parameters_separates_representations_and_revalidates(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=100)
    monkeypatch.setattr(github_http, "time", clock)
    requests = []

    def upstream(request):
        requests.append(request)
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304, headers={"etag": '"v2"'})
        return httpx.Response(200, json=[1], headers={
            "etag": '"v1"', "link": '<https://api.github.com/repos/o/r/releases?page=2>; rel="next"',
        })

    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(upstream))

    async def exercise():
        async with httpx.AsyncClient() as client:
            with github_http.use(github_http.GitHubHTTP(client)):
                params = {"page": "1", "per_page": "5"}
                await tools._get(SETTINGS, RELEASES, params=params)
                cached = await tools._get(SETTINGS, RELEASES, params={"per_page": "5", "page": "1"})
                assert cached.json() == [1] and "next" in cached.links
                assert len(requests) == 1
                await tools._get(SETTINGS, RELEASES, params=params, text_match=True)
                other = SimpleNamespace(github_token="other-synthetic-token", github_timeout_seconds=5)
                await tools._get(other, RELEASES, params=params)
                assert len(requests) == 3

                clock.now += 46
                items, more = await tools._request_list(SETTINGS, RELEASES, params=params)
                assert items == [1] and more
                assert requests[-1].headers["If-None-Match"] == '"v1"'
                cached = await tools._get(SETTINGS, RELEASES, params=params)
                assert cached.headers["etag"] == '"v2"' and len(requests) == 4

    asyncio.run(exercise())


def test_cache_sha_ttl_and_lru_limits(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=100)
    monkeypatch.setattr(github_http, "time", clock)
    monkeypatch.setattr(github_http, "_CACHE_MAX_ENTRIES", 2)
    monkeypatch.setattr(github_http, "_CACHE_MAX_BYTES", 2000)
    requests = []

    def upstream(request):
        requests.append(request.url.path)
        return httpx.Response(200, content=b"x" * (2000 if request.url.path.endswith("large") else 30))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            state = github_http.GitHubHTTP(client)
            with github_http.use(state):
                path = f"/repos/{REPO}/contents/a.py"
                await tools._get(SETTINGS, path, params={"ref": "a" * 40})
                clock.now += 60
                await tools._get(SETTINGS, path, params={"ref": "a" * 40})
                assert requests == [path]
                await tools._get(SETTINGS, RELEASES)
                await tools._get(SETTINGS, path, params={"ref": "a" * 40})
                await tools._get(SETTINGS, f"/repos/{REPO}/issues/1")
                assert [key[0] for key in state.responses] == [path, f"/repos/{REPO}/issues/1"]
                await tools._get(SETTINGS, f"/repos/{REPO}/contents/large")
                assert len(state.responses) == 2
                assert state.response_bytes <= 2000

    asyncio.run(exercise())


@pytest.fixture
def sleep(monkeypatch):
    delay = AsyncMock()
    monkeypatch.setattr(github_http, "asyncio", SimpleNamespace(sleep=delay))
    return delay


def test_get_retries_transient_errors_twice(monkeypatch, sleep):
    attempts = []

    def upstream(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ConnectError("connection dropped", request=request)
        return httpx.Response(503 if len(attempts) == 2 else 200, json=[])

    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(upstream))
    result = asyncio.run(tools.handle("github_list_releases", {"repo": REPO}, SETTINGS))
    assert result["success"] is True and len(attempts) == 3
    assert [step.args[0] for step in sleep.await_args_list] == [0.25, 0.5]


@pytest.mark.parametrize("status", [502, 503, 504])
def test_get_stops_after_two_gateway_retries(monkeypatch, sleep, status):
    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(lambda _: httpx.Response(status)))
    result = asyncio.run(tools.handle("github_list_releases", {"repo": REPO}, SETTINGS))
    assert result["code"] == "GITHUB_API_ERROR" and sleep.await_count == 2


@pytest.mark.parametrize("headers", [
    {"Retry-After": "2"},
    {"Retry-After": formatdate(1002, usegmt=True)},
    {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1002"},
])
def test_rate_limit_waits_only_once_for_short_retry(monkeypatch, sleep, headers):
    monkeypatch.setattr(github_http, "time", SimpleNamespace(time=lambda: 1000))
    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(lambda _: httpx.Response(403, headers=headers)))
    result = asyncio.run(tools.handle("github_list_releases", {"repo": REPO}, SETTINGS))
    assert result["code"] == "GITHUB_RATE_LIMITED"
    assert result["retry_after_seconds"] == 2
    assert result["reset_at"] == datetime.fromtimestamp(1002, tz=timezone.utc).isoformat()
    sleep.assert_awaited_once_with(2)


def test_long_rate_limit_returns_retry_metadata_without_waiting(monkeypatch, sleep):
    monkeypatch.setattr(github_http, "time", SimpleNamespace(time=lambda: 1000))
    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(lambda _: httpx.Response(
        429, headers={"Retry-After": "30", "X-RateLimit-Reset": "1030"},
    )))
    result = asyncio.run(tools.handle("github_list_releases", {"repo": REPO}, SETTINGS))
    assert result["code"] == "GITHUB_RATE_LIMITED"
    assert result["retry_after_seconds"] == 30
    assert result["reset_at"] == "1970-01-01T00:17:10+00:00"
    sleep.assert_not_awaited()


@pytest.mark.parametrize(("error", "code"), [
    (404, "NOT_FOUND"), (401, "GITHUB_AUTH_ERROR"), (403, "GITHUB_FORBIDDEN"),
    (422, "GITHUB_VALIDATION_ERROR"), (httpx.ReadTimeout, "GITHUB_TIMEOUT"),
    (httpx.ConnectError, "GITHUB_NETWORK_ERROR"),
])
def test_github_error_code_mapping(monkeypatch, sleep, error, code):
    def upstream(request):
        if isinstance(error, int):
            return httpx.Response(error)
        raise error("test error", request=request)

    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(upstream))
    result = asyncio.run(tools.handle("github_list_releases", {"repo": REPO}, SETTINGS))
    assert result["code"] == code
    assert sleep.await_count == (0 if isinstance(error, int) else 2)


@pytest.mark.parametrize("status", [403, 404, 429, 503])
def test_repo_probe_cache_denies_search_only_for_confirmed_inaccessible_repo(monkeypatch, sleep, status):
    clock = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now, now=100)
    monkeypatch.setattr(github_http, "time", clock)
    requests = []
    repo_status = status

    def upstream(request):
        requests.append(request.url.path)
        if request.url.path.startswith("/search/"):
            return httpx.Response(422)
        return httpx.Response(repo_status, json={"full_name": REPO, "has_issues": False})

    async def exercise():
        nonlocal repo_status
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with github_http.use(github_http.GitHubHTTP(client)):
                async def search(tool, settings=SETTINGS, repo=REPO):
                    return await tools.handle(tool, {"repo": repo, "query": "x"}, settings)

                first = await search("github_search_issues")
                request_count = len(requests)
                cached = await search("github_code_search", repo=REPO.upper())
                if status in {403, 404}:
                    assert first["code"] == "REPO_NOT_ACCESSIBLE" and "cached" not in first
                    assert cached["code"] == "REPO_NOT_ACCESSIBLE" and cached["cached"] is True
                    assert len(requests) == request_count
                    other = SimpleNamespace(github_token="different-token", github_timeout_seconds=5)
                    await search("github_code_search", other)
                    assert requests[request_count:] == ["/search/code", f"/repos/{REPO}"]
                    clock.now += 301
                    repo_status = 200
                    assert (await search("github_search_prs"))["code"] == "GITHUB_VALIDATION_ERROR"
                else:
                    assert first["code"] == cached["code"] == "GITHUB_VALIDATION_ERROR"
                    assert requests[request_count] == "/search/code"

    asyncio.run(exercise())


def test_accessible_repo_probe_cache_retains_tool_specific_diagnostics(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=100)
    monkeypatch.setattr(github_http, "time", clock)
    requests = []

    def upstream(request):
        requests.append(request.url.path)
        if request.url.path == f"/repos/{REPO}":
            return httpx.Response(200, json={"full_name": REPO, "has_issues": False})
        return httpx.Response(200, json={"items": []})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with github_http.use(github_http.GitHubHTTP(client)):
                for tool, note, advance in [
                    ("github_search_issues", "disabled", 0),
                    ("github_code_search", "indexed", 600),
                    ("github_search_prs", "pull request", 301),
                ]:
                    clock.now += advance
                    result = await tools.handle(tool, {"repo": REPO, "query": "x"}, SETTINGS)
                    assert note in result["data"]["repo_access"]["note"]
                assert requests.count(f"/repos/{REPO}") == 2

    asyncio.run(exercise())

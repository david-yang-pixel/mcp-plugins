from __future__ import annotations

import asyncio
import base64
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


def _file(text: str, **headers):
    return httpx.Response(200, headers=headers, json={
        "type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode(),
    })


async def _read(settings=SETTINGS, **args):
    return await tools.handle("github_get_file", {"repo": REPO, "path": "a", **args}, settings)


def test_file_readers_share_fetch_not_cancellation_tokens_refs_or_errors():
    started = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def upstream(request):
        key = (request.headers["Authorization"], request.url.params["ref"])
        requests.append(key)
        started.set()
        await release.wait()
        if key[0] == "Bearer denied":
            return httpx.Response(403)
        return _file(f"first\n{key[1]}\nlast")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            state = github_http.GitHubHTTP(client)
            with github_http.use(state):
                denied = SimpleNamespace(github_token="denied", github_timeout_seconds=5)
                caller = asyncio.create_task(_read(ref="main"))
                await started.wait()
                readers = asyncio.gather(
                    _read(ref="main", start_line=1, end_line=1),
                    _read(ref="main", start_line=2),
                    _read(ref="other", start_line=2),
                    _read(denied, ref="main"), _read(denied, ref="main"),
                )
                await asyncio.sleep(0)
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                release.set()
                a, b, c, d, e = await readers
                assert [v["data"]["content"] for v in (a, b, c)] == ["first\n", "main\nlast", "other\nlast"]
                assert d["code"] == e["code"] == "GITHUB_FORBIDDEN"
                assert len(requests) == 3 and not state.pending
                assert (await _read(denied, ref="main"))["code"] == "GITHUB_FORBIDDEN"
                assert len(requests) == 4

    asyncio.run(exercise())


def test_first_whole_file_read_retains_only_http_body_until_reused():
    async def exercise():
        transport = httpx.MockTransport(lambda request: _file("A\r\n二\u2028C\nD"))
        async with httpx.AsyncClient(transport=transport) as client:
            state = github_http.GitHubHTTP(client)
            with github_http.use(state):
                first = await _read(max_chars=4)
                entry = next(iter(state.responses.values()))
                size = state.response_bytes
                assert entry.file is None
                assert first["data"]["total_lines"] == 4 and first["data"]["content_chars"] == 8
                assert first == await _read(max_chars=4)
                assert entry.file is not None and state.response_bytes == size + entry.file.size()
                assert (await _read(start_line=2, end_line=2))["data"]["content"] == "二\u2028"

    asyncio.run(exercise())


def test_indexed_file_revalidates_and_drops_old_data_on_changes_or_revocation(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=0)
    monkeypatch.setattr(github_http, "time", clock)
    pending = iter([_file("A\r\n二\u2028C\nD", etag='"1"'), httpx.Response(304),
                    _file("changed", etag='"2"'), httpx.Response(403), _file("restored")])
    conditions = []

    def upstream(request):
        conditions.append(request.headers.get("if-none-match"))
        return next(pending)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            state = github_http.GitHubHTTP(client)
            with github_http.use(state):
                first = (await _read(start_line=1))["data"]
                first["path"] = "modified by caller"
                entry = next(iter(state.responses.values()))
                assert entry.file is not None and state.response_bytes >= len(entry.content) + entry.file.size()
                part = (await _read(start_line=2, end_line=3, max_chars=3))["data"]
                assert part["path"] is None and part["content"] == "二\u2028C"
                assert (part["total_lines"], part["end_line"], part["content_chars"]) == (4, 3, 4)
                assert (await _read(start_line=6))["data"]["content"] == ""
                assert len(conditions) == 1
                clock.now += 46
                assert (await _read(start_line=4))["data"]["content"] == "D"
                clock.now += 46
                assert (await _read())["data"]["content"] == "changed"
                clock.now += 46
                assert (await _read())["code"] == "GITHUB_FORBIDDEN"
                assert state.response_bytes == 0
                assert (await _read())["data"]["content"] == "restored"
                assert conditions == [None, '"1"', '"1"', '"2"', None]

    asyncio.run(exercise())


def test_file_index_obeys_cache_control_and_shared_byte_budget(monkeypatch):
    def upstream(request):
        ref = request.url.params["ref"]
        if ref == "huge":
            return _file("\n" * 1000)
        return _file("abc", **{"cache-control": ref})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            state = github_http.GitHubHTTP(client)
            with github_http.use(state):
                await _read(ref="no-store", end_line=1)
                assert not state.responses
                await _read(ref="main", end_line=1)
                entry = next(iter(state.responses.values()))
                monkeypatch.setattr(github_http, "_CACHE_MAX_BYTES", entry.size + 100)
                await _read(ref="next", end_line=1)
                assert len(state.responses) == 1 and entry.key not in state.responses
                assert state.response_bytes <= github_http._CACHE_MAX_BYTES
                monkeypatch.setattr(github_http, "_CACHE_MAX_BYTES", 4000)
                assert (await _read(ref="huge", end_line=1))["data"]["total_lines"] == 1000
                assert list(state.responses.values())[-1].file is None
                assert state.response_bytes <= 4000

    asyncio.run(exercise())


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

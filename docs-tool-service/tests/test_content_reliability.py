from __future__ import annotations

import asyncio
import gc
import json
import threading
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from docs_tool_service import cache, tools
from docs_tool_service.app import create_app
from docs_tool_service.settings import Settings, get_settings

DOCS = "https://docs.dify.ai"
ENT = "https://enterprise-docs.dify.ai"
SITE = "https://dify.ai"


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    return clock


@pytest.mark.parametrize("key", [tools.COMMUNITY_SOURCE, ("3.5.x", "en"), "versions", "site"])
def test_singleflight_on_missing_and_hard_expired_entries(clock, key):
    async def run():
        stored = cache.RefreshCache(4)
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def load():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return cache.Loaded(calls)

        async def read():
            return (await stored.get(key, load, ttl=20, stale=120)).value

        for expected in (1, 2):
            started.clear()
            release.clear()
            callers = [asyncio.create_task(read()) for _ in range(6)]
            await started.wait()
            callers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await callers[0]
            assert calls == expected
            release.set()
            assert await asyncio.gather(*callers[1:]) == [expected] * 5
            clock.now += 140

    asyncio.run(run())


def test_soft_expiry_serves_stale_retries_after_failure_and_obeys_hard_expiry(clock, caplog):
    async def run():
        stored = cache.RefreshCache(1)
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def load():
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
                await release.wait()
                raise ValueError("synthetic refresh failure")
            if calls >= 3:
                raise ValueError("synthetic upstream unavailable")
            return cache.Loaded("original")

        async def read():
            return (await stored.get("key", load, ttl=10, stale=120)).value

        assert await read() == "original"
        clock.now = 111
        assert await asyncio.gather(*(read() for _ in range(8))) == ["original"] * 8
        await started.wait()
        assert calls == 2
        refresh = stored._tasks["key"]
        release.set()
        with pytest.raises(ValueError, match="refresh failure"):
            await refresh
        clock.now = 170
        assert await read() == "original"
        assert calls == 2
        clock.now = 230
        with pytest.raises(ValueError, match="unavailable"):
            await read()
        assert calls == 3

    asyncio.run(run())
    assert "keeping cached data" in caplog.text


def test_lru_and_successful_refresh_release_old_snapshots(clock):
    async def run():
        stored = cache.RefreshCache(2)

        async def load():
            return cache.Loaded(tools._build_corpus([]))

        original = weakref.ref((await stored.get("a", load, ttl=10)).value)
        await stored.get("b", load, ttl=10)
        await stored.get("a", load, ttl=10)
        await stored.get("c", load, ttl=10)
        assert list(stored._entries) == ["a", "c"]
        clock.now += 11
        latest = await stored.get("a", load, ttl=10)
        await asyncio.sleep(0)
        gc.collect()
        assert original() is None
        assert latest.value is stored._entries["a"].value

    asyncio.run(run())


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_transport_and_retryable_responses_back_off_and_honor_retry_after(monkeypatch, status):
    attempts = 0
    pauses = []

    def send(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("synthetic timeout", request=request)
        if attempts == 2:
            return httpx.Response(status, headers={"Retry-After": "3"})
        return httpx.Response(200, text="ok")

    async def sleep(delay):
        pauses.append(delay)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            text, _, _ = await tools._fetch_text_with_client(
                client, DOCS, allowed_hosts=tools.DOCS_HOSTS, max_bytes=128,
            )
        assert text == "ok"

    monkeypatch.setattr(tools.asyncio, "sleep", sleep)
    asyncio.run(run())
    assert attempts == 3
    assert pauses == [0.25, 3.0]
    assert tools._retry_after_seconds("invalid") == 0
    assert tools._retry_after_seconds(format_datetime(datetime.now(UTC) + timedelta(seconds=30))) > 25


@pytest.mark.parametrize(("failures", "error"), [(1, None), (2, "OFFICIAL_CONTENT_REFRESH_ERROR"), (5, "OFFICIAL_CONTENT_REFRESH_ERROR")])
def test_page_batch_failure_threshold_and_partial_ttl(clock, failures, error, caplog):
    urls = [f"{DOCS}/zh/cloud/page-{i}.md" for i in range(5)]

    def send(request):
        url = str(request.url)
        if url == f"{DOCS}/llms-full.txt":
            return httpx.Response(200, text=f"# Guide\nSource: {DOCS}/en/cloud/guide\n\nsetup")
        if url == f"{DOCS}/_llms/zh.md":
            return httpx.Response(200, text="\n".join(f"- [Setup]({url})" for url in urls))
        if url == f"{DOCS}/_llms/ja.md":
            return httpx.Response(200, text="# Japanese")
        if url in urls[:failures]:
            return httpx.Response(404)
        assert url in urls
        return httpx.Response(200, text="# Setup\n\n设置工作流")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            state = tools.ContentState(client=client)
            with tools.use_content_state(state):
                result = await tools.handle("official_docs_search", {"source": "community", "query": "工作流"}, Settings())
            if error:
                assert result["code"] == error
                assert not state.docs._entries
            else:
                assert result["success"]
                assert len(result["data"]["results"]) == 4
                assert any("1 of 5 pages failed" in notice for notice in result["data"]["notices"])
                assert "1 of 5 pages failed" in caplog.text
                entry = state.docs._entries[tools.COMMUNITY_SOURCE]
                assert entry.refresh_at == clock.now + 60
                assert entry.expires_at < clock.now + Settings().docs_corpus_ttl_seconds

    asyncio.run(run())


@pytest.mark.parametrize("content_type,code", [("text/plain", "OFFICIAL_CONTENT_TOO_LARGE"), ("image/png", "OFFICIAL_CONTENT_UNREADABLE")])
def test_invalid_upstream_page_does_not_report_bad_argument(monkeypatch, content_type, code):
    def send(request):
        return httpx.Response(200, headers={"content-type": content_type}, content=b"long body")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            with tools.use_content_state(tools.ContentState(client=client)):
                error = await tools.handle("official_site_read", {"url": SITE}, Settings())
                assert error["code"] == code
                error = await tools.handle("official_site_read", {"url": SITE, "refresh": "yes"}, Settings())
                assert error["code"] == "BAD_ARGUMENT"

    monkeypatch.setattr(tools, "MAX_DOWNLOAD_BYTES", 3)
    asyncio.run(run())


def test_page_cache_refresh_and_expiry_pagination_and_locators(clock):
    original = "# Intro\n\nFirst paragraph.\n\n## C# Setup\n\nuse the needle.\n\n## End\n\nOutro."
    requests: Counter[str] = Counter()

    def send(request):
        url = str(request.url)
        requests[url] += 1
        return httpx.Response(200, text=original if requests[url] == 1 else original + " New.")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            with tools.use_content_state(tools.ContentState(client=client)):
                settings = Settings.model_construct(docs_page_cache_ttl_seconds=10)

                async def read(**options):
                    result = await tools.handle("official_docs_read", {"url": f"{DOCS}/en/guide", **options}, settings)
                    assert result["success"], result
                    return result["data"]

                first = await read(max_chars=32)
                assert first["content"] == "# Intro\n\nFirst paragraph.\n\n"
                second = await read(offset=first["next_offset"])
                assert first["content"] + second["content"] == original
                headings = {heading["title"]: heading["offset"] for heading in first["headings"]}
                assert headings["C# Setup"] == original.index("## C# Setup")
                assert (await read(section="setup"))["offset"] == headings["C# Setup"]
                assert (await read(section="setup", query="NEEDLE"))["offset"] == original.index("needle")
                assert (await read(section="end", query="needle"))["notices"]
                assert (await read(offset=2, section="setup"))["offset"] == 2
                assert sum(requests.values()) == 1
                assert (await read(refresh=True))["content"] == original + " New."
                clock.now += 10
                await read()
                assert requests[f"{DOCS}/en/guide.md"] == 3

    asyncio.run(run())


def test_read_keeps_code_examples_and_html_structure():
    image = "https://example.com/sample.png"
    fenced = f"````sh\ncurl '{image}'\n\n\n```\n# Example\n````\n"
    source = f"# Guide\n\n{fenced}\n![Diagram]({image})\n\n## Details\n"
    page = tools._prepare_read_page(source, "text/markdown", DOCS, True)
    assert fenced in page.content
    assert page.content.count(image) == 1
    assert [heading.title for heading in page.headings] == ["Guide", "Details"]
    assert image in tools._clean_content(f"~~~sh\ncurl '{image}'\n")

    html = f"""<title>Site</title><nav>Menu</nav><main><h1>Setup</h1>
        <h2>Example</h2><pre><code>curl {image}\n\n    indented</code></pre>
        <table><tr><th>Param</th><th>Value</th></tr><tr><td>user</td><td>demo</td></tr></table>
        <p>See <a href="/docs">the <strong>guide</strong></a>.</p></main>"""
    rendered = tools._prepare_read_page(html, "text/html", SITE, False)
    assert "## Example" in rendered.content
    assert f"curl {image}\n\n    indented" in rendered.content
    assert "Param | Value\nuser | demo" in rendered.content
    assert f"[the guide]({SITE}/docs)" in rendered.content
    assert [heading.title for heading in rendered.headings] == ["Setup", "Example"]


def test_health_is_available_during_prewarm_and_cpu_work_uses_a_worker(monkeypatch):
    created = []
    started = threading.Event()
    release = threading.Event()
    parse = tools._parse_llms_full
    make_document = tools._document_from_page
    search = tools._search_corpora
    threads = {}

    def blocked_parse(text, **kwargs):
        threads["parse"] = threading.get_ident()
        started.set()
        assert release.wait(3)
        return parse(text, **kwargs)

    def track_make(*args):
        threads["document"] = threading.get_ident()
        return make_document(*args)

    def track_search(*args, **kwargs):
        threads["search"] = threading.get_ident()
        return search(*args, **kwargs)

    async def send(request):
        url = str(request.url)
        threads["http"] = threading.get_ident()
        if url == f"{DOCS}/llms-full.txt":
            return httpx.Response(200, text=f"# Guide\nSource: {DOCS}/en/cloud/guide\n\nsetup")
        if url == f"{DOCS}/_llms/zh.md":
            return httpx.Response(200, text=f"- [Setup]({DOCS}/zh/cloud/guide.md)")
        if url == f"{DOCS}/_llms/ja.md":
            return httpx.Response(200, text="# Japanese")
        if url == f"{DOCS}/zh/cloud/guide.md":
            return httpx.Response(200, text="# Setup")
        return httpx.Response(404)

    def make_client(_):
        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        created.append(client)
        return client

    monkeypatch.setattr(tools, "_http_client", make_client)
    monkeypatch.setattr(tools, "_parse_llms_full", blocked_parse)
    monkeypatch.setattr(tools, "_document_from_page", track_make)
    monkeypatch.setattr(tools, "_search_corpora", track_search)
    monkeypatch.setenv("DOCS_TOOL_SERVICE_PREWARM", "true")
    monkeypatch.setenv("DOCS_TOOL_SERVICE_API_KEY", "mock-key")
    get_settings.cache_clear()
    try:
        with TestClient(create_app()) as client, ThreadPoolExecutor() as executor:
            try:
                assert started.wait(3)
                assert executor.submit(client.get, "/health").result(timeout=2).status_code == 200
            finally:
                release.set()
            response = client.post(
                "/mcp", headers={"Authorization": "Bearer mock-key"},
                json={"id": 1, "method": "tools/call", "params": {
                    "name": "official_docs_search", "arguments": {"source": "community", "query": "setup"},
                }},
            )
            assert response.json()["result"]["structuredContent"]["data"]["results"]
            assert len(created) == 1
            assert not created[0].is_closed
            assert all(threads[name] != threads["http"] for name in ("parse", "document", "search"))
        assert created[0].is_closed
    finally:
        get_settings.cache_clear()


def test_cache_ttl_settings_match_deployment():
    from pathlib import Path

    runtime = Path(__file__).resolve().parents[1] / "deploy" / "runtime.json"
    settings = Settings.model_validate(json.loads(runtime.read_text())["environment"])
    assert settings.docs_cache_ttl_seconds == 900
    assert settings.docs_corpus_ttl_seconds == 21_600
    assert settings.docs_stale_ttl_seconds == 3_600
    assert settings.docs_page_cache_ttl_seconds == 900
    assert settings.docs_prewarm is True


def test_invalid_sitemap_maps_to_a_refresh_error():
    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text="<broken>"))
        async with httpx.AsyncClient(transport=transport) as client:
            with tools.use_content_state(tools.ContentState(client=client)):
                result = await tools.handle("official_site_list", {}, Settings())
                assert result["code"] == "OFFICIAL_CONTENT_REFRESH_ERROR"

    asyncio.run(run())


@pytest.mark.parametrize("body", [[], [1], 3, "request", False, None])
def test_mcp_rejects_non_object_json_roots(monkeypatch, body):
    monkeypatch.setenv("DOCS_TOOL_SERVICE_API_KEY", "mock-key")
    get_settings.cache_clear()
    try:
        with TestClient(create_app()) as client:
            response = client.post(
                "/mcp", headers={"Authorization": "Bearer mock-key", "Content-Type": "application/json"},
                content=json.dumps(body),
            )
            assert response.status_code == 200
            assert response.json()["error"]["code"] == -32600
            response = client.post("/mcp", headers={"Authorization": "Bearer wrong-key"}, json={})
            assert response.status_code == 401
    finally:
        get_settings.cache_clear()


def test_idle_sweep_releases_snapshots_only_after_stale_window(clock, monkeypatch):
    monkeypatch.setattr(tools, "CACHE_SWEEP_SECONDS", 0)

    async def load():
        return cache.Loaded(tools._build_corpus([]))

    async def run():
        before = asyncio.all_tasks()
        async with tools.content_lifespan(Settings.model_construct(docs_prewarm=False)) as state:
            snapshot = weakref.ref((await state.docs.get("a", load, ttl=10, stale=20)).value)
            clock.now += 29
            await asyncio.sleep(0)
            assert snapshot() is not None
            clock.now += 1
            await asyncio.sleep(0)
            assert not state.docs._entries
            assert snapshot() is None
        assert asyncio.all_tasks() == before

    asyncio.run(run())


def test_expiry_during_refresh_preserves_singleflight(clock):
    async def run():
        stored = cache.RefreshCache(2)
        release = asyncio.Event()
        calls = 0

        async def load():
            nonlocal calls
            calls += 1
            if calls > 1:
                await release.wait()
            return cache.Loaded(calls)

        async def read():
            return (await stored.get("a", load, ttl=5, stale=5)).value

        assert await read() == 1
        clock.now += 5
        assert await read() == 1
        await asyncio.sleep(0)
        clock.now += 5
        stored.prune_expired()
        assert not stored._entries
        reader = asyncio.create_task(read())
        await asyncio.sleep(0)
        assert not reader.done()
        release.set()
        assert await reader == 2
        assert calls == 2

    asyncio.run(run())


def test_version_cache_fits_all_languages_and_evicts_previous_version(clock):
    async def run():
        stored = tools.ContentState().version_corpora

        async def load():
            return cache.Loaded(tools._build_corpus([]))

        for version in ("3.5.x", "3.6.x"):
            for lang in tools.DOC_LANGUAGES:
                await stored.get((version, lang), load, ttl=100)
        assert list(stored._entries) == [("3.6.x", lang) for lang in tools.DOC_LANGUAGES]

    asyncio.run(run())


def test_index_shares_identical_frequency_tuples_without_merging_terms():
    corpus = tools._build_corpus([
        tools.Document(title="Guide", url=f"{DOCS}/en/{i}", content=body, source=tools.COMMUNITY_SOURCE)
        for i, body in enumerate(("alpha beta", "alpha alpha gamma"))
    ])
    assert corpus.postings["alpha"][0] == (0, 0, 0, 1)
    assert corpus.postings["alpha"][0] is corpus.postings["gamma"][1]
    assert corpus.postings["alpha"][1] == (0, 0, 0, 2)
    assert set(corpus.postings["beta"]) == {0}


def test_background_refresh_bridges_idle_gap_without_extending_stale_data(clock, monkeypatch):
    async def run():
        settings = Settings.model_construct(docs_prewarm=True)
        state = tools.ContentState()
        calls = Counter()
        gate = asyncio.Event()

        async def load(source, settings):
            calls[source] += 1
            if calls[source] == 2:
                await gate.wait()
            return tools._build_corpus([tools.Document(
                str(calls[source]), f"{DOCS}/en/example", "setup", source,
            )])

        monkeypatch.setattr(tools, "_refresh_docs_corpus", load)
        with tools.use_content_state(state):
            await tools._refresh_current(settings)
            await tools._refresh_current(settings)
            assert list(calls.values()) == [1, 1]
            clock.now += settings.docs_corpus_ttl_seconds + 1
            await tools._refresh_current(settings)
            await asyncio.sleep(0)
            stale = await tools._load_docs_corpus(tools.COMMUNITY_SOURCE, settings)
            assert stale.value.documents[0].title == "1"
            assert list(calls.values()) == [2, 2]
            gate.set()
            await asyncio.gather(*state.docs._tasks.values())
            clock.now += settings.docs_stale_ttl_seconds + 1
            for source in tools.DOCS_FULL_URLS:
                fresh = await tools._load_docs_corpus(source, settings)
                assert fresh.value.documents[0].title == "2"
            assert list(calls.values()) == [2, 2]
            assert not state.version_corpora._entries

    asyncio.run(run())


def test_enterprise_refresh_uses_new_version_for_both_translations(clock):
    version = "3-5-x"
    indexes = []

    def send(request):
        url = str(request.url)
        if url == f"{ENT}/llms.txt":
            return httpx.Response(200, text=f"- [Latest]({ENT}/_llms/en/{version}.txt)")
        if url == f"{ENT}/llms-full.txt":
            return httpx.Response(200, text=f"# Guide\nSource: {ENT}/en/guide\n\nsetup")
        indexes.append(url)
        return httpx.Response(200, text="# Index")

    async def run():
        nonlocal version
        settings = Settings.model_construct()
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            state = tools.ContentState(client=client)
            with tools.use_content_state(state):
                await tools._load_docs_corpus(tools.ENTERPRISE_SOURCE, settings)
                clock.now += settings.docs_corpus_ttl_seconds + 1
                version = "3-6-x"
                await tools._load_docs_corpus(tools.ENTERPRISE_SOURCE, settings)
                await asyncio.gather(*state.docs._tasks.values())
        assert indexes == [
            f"{ENT}/_llms/{lang}/{slug}.md"
            for slug in ("3-5-x", "3-6-x") for lang in ("zh", "ja")
        ]

    asyncio.run(run())


def test_unchanged_corpus_reuses_index_and_detects_changes():
    doc = tools.Document("Title", f"{DOCS}/en/guide", "alpha", tools.COMMUNITY_SOURCE)
    old = tools._build_corpus([doc])
    assert tools._build_corpus([doc, doc], previous=old) is old
    changed = tools.Document("Title", doc.url, "beta", doc.source)
    new = tools._build_corpus([changed], previous=old)
    assert "beta" in new.postings and "alpha" not in new.postings
    assert tools._build_corpus([doc], previous=old, notices=("partial",)).notices == ("partial",)


def test_translated_fetches_share_budget_and_preserve_order():
    async def run():
        active = peak = 0

        async def send(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.001)
            active -= 1
            return httpx.Response(200, text="Guide")

        refs = [tools.PageReference(str(i), f"{DOCS}/zh/{i}.md", "") for i in range(25)]
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            with tools.use_content_state(tools.ContentState(client=client)):
                results = await asyncio.gather(*(
                    tools._fetch_documents(client, refs, source=source) for source in tools.DOCS_FULL_URLS
                ))
        assert 1 < peak <= tools.PAGE_FETCH_CONCURRENCY
        for documents, notice in results:
            assert not notice
            assert [d.title for d in documents] == [r.title for r in refs]

    asyncio.run(run())

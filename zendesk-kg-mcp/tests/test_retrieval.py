import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from zendesk_kg_mcp import retrieval
from zendesk_kg_mcp.app import create_app
from zendesk_kg_mcp.models import RetrievalRequest
from zendesk_kg_mcp.retrieval import RetrievalClient, RetrievalError
from zendesk_kg_mcp.settings import Settings

SETTINGS = Settings(api_key="synthetic-test-mcp", upstream_api_key="synthetic-test-upstream")
REQUEST = RetrievalRequest(query="synthetic-query-canary", topK=2)


def payload(search_id):
    return {"searchId": search_id, "results": [{"ticketId": "test-ticket", "resolutionStatus": "attempted"}]}


@pytest.mark.parametrize("transient", [502, 503, 504, httpx.ConnectError("synthetic"), httpx.ConnectTimeout("synthetic")])
def test_retries_transient_failure_once(transient):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            if isinstance(transient, Exception):
                raise transient
            return httpx.Response(transient)
        return httpx.Response(200, json=payload("retried"))

    async def verify():
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
        try:
            assert await backend.search(REQUEST) == payload("retried")
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert len(calls) == 2 and calls[0].content == calls[1].content


@pytest.mark.parametrize("failure,attempts,code", [
    (503, 2, "UPSTREAM_HTTP_ERROR"),
    (400, 1, "UPSTREAM_BAD_REQUEST"),
    (429, 1, "UPSTREAM_RATE_LIMITED"),
    (httpx.ReadTimeout("synthetic"), 1, "UPSTREAM_TIMEOUT"),
])
def test_retry_limit_and_no_error_caching(failure, attempts, code):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls <= attempts:
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure)
        return httpx.Response(200, json=payload("recovered"))

    async def verify():
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
        try:
            with pytest.raises(RetrievalError) as error:
                await backend.search(REQUEST)
            assert error.value.code == code
            assert calls == attempts
            assert await backend.search(REQUEST) == payload("recovered")
        finally:
            await backend.aclose()

    asyncio.run(verify())


def test_retry_cannot_exceed_total_budget(monkeypatch):
    monkeypatch.setattr(retrieval.random, "uniform", lambda lower, upper: 0)
    settings = Settings(api_key=SETTINGS.api_key, upstream_api_key=SETTINGS.upstream_api_key, timeout_seconds=0.7)
    calls = 0
    retry_cancelled = False

    async def handler(request):
        nonlocal calls, retry_cancelled
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            retry_cancelled = True
            raise

    async def verify():
        backend = RetrievalClient(settings, httpx.MockTransport(handler))
        try:
            with pytest.raises(RetrievalError) as error:
                await backend.search(REQUEST)
            assert error.value.code == "UPSTREAM_TIMEOUT"
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert (calls, retry_cancelled) == (2, True)


def test_short_budget_skips_retry():
    settings = Settings(upstream_api_key=SETTINGS.upstream_api_key, timeout_seconds=0.1)
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(504)

    async def verify():
        backend = RetrievalClient(settings, httpx.MockTransport(handler))
        try:
            with pytest.raises(RetrievalError) as error:
                await backend.search(REQUEST)
            assert error.value.status == 504
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert calls == 1


def test_cache_ttl_lru_canonical_keys_and_refresh(monkeypatch):
    now = 100.0
    monkeypatch.setattr(retrieval, "monotonic", lambda: now)
    assert SETTINGS.cache_ttl_seconds == 180
    assert retrieval.MAX_CACHE_ENTRIES == 128
    monkeypatch.setattr(retrieval, "MAX_CACHE_ENTRIES", 2)
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=payload(str(len(calls))))

    async def verify():
        nonlocal now
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
        a = RetrievalRequest(query="a", channelWeights={"fulltext": 2, "issue_vector": 1})
        a_reordered = RetrievalRequest(query="a", channelWeights={"issue_vector": 1, "fulltext": 2})
        b, c = (RetrievalRequest(query=name) for name in ("b", "c"))
        try:
            first = await backend.search(a)
            assert first == payload("1")
            first["results"][0]["ticketId"] = "caller-mutation"
            assert await backend.search(b) == payload("2")
            assert await backend.search(a_reordered) == payload("1") | {"cached": True}
            assert await backend.search(c) == payload("3")
            assert await backend.search(a) == payload("1") | {"cached": True}
            assert await backend.search(b) == payload("4")
            assert await backend.search(a, force_refresh=True) == payload("5")
            now += 179
            assert await backend.search(a) == payload("5") | {"cached": True}
            now += 1
            assert await backend.search(a) == payload("6")
            assert await backend.search(a.model_copy(update={"topK": 1})) == payload("7")
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert [call["query"] for call in calls] == ["a", "b", "c", "b", "a", "a", "a"]


def test_singleflight_survives_caller_cancellation_with_cache_disabled(monkeypatch):
    monkeypatch.setenv("ZENDESK_KG_MCP_CACHE_TTL_SECONDS", "0")
    settings = Settings(upstream_api_key=SETTINGS.upstream_api_key)
    assert settings.cache_ttl_seconds == 0

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def handler(request):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return httpx.Response(200, json=payload(str(calls)))

        backend = RetrievalClient(settings, httpx.MockTransport(handler))
        try:
            leader = asyncio.create_task(backend.search(REQUEST))
            await entered.wait()
            follower = asyncio.create_task(backend.search(REQUEST, force_refresh=True, exclude_attempted_only=True))
            await asyncio.sleep(0)
            leader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leader
            release.set()
            assert await follower == {"searchId": "1", "results": []}
            assert calls == 1
            assert await backend.search(REQUEST) == payload("2")
        finally:
            await backend.aclose()

    asyncio.run(verify())


def test_shared_client_uses_layered_timeouts_and_closes_with_lifespan():
    calls = []

    class Transport(httpx.MockTransport):
        closed = False

        async def aclose(self):
            self.closed = True
            await super().aclose()

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=payload("pooled"), headers={"Set-Cookie": "session=synthetic; Path=/"})

    transport = Transport(handler)
    backend = RetrievalClient(SETTINGS, transport)
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        for query in ("first", "second"):
            response = client.post("/mcp", headers={"Authorization": f"Bearer {SETTINGS.api_key.get_secret_value()}",
                "Accept": "application/json"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search_historical_tickets", "arguments": {"query": query}}})
            assert not response.json()["result"]["isError"]
        assert not transport.closed
    assert transport.closed
    assert len(calls) == 2
    for request in calls:
        assert request.extensions["timeout"] == {"connect": 5.0, "read": 45, "write": 10.0, "pool": 5.0}
        assert "Cookie" not in request.headers


def test_streaming_limit_closes_body_without_reading_remaining_chunks():
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a" * 800
            yield b"b" * 800
            pytest.fail("read past the streaming size limit")

        async def aclose(self):
            self.closed = True

    stream = Stream()
    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=stream,
        headers={"Content-Type": "application/json"}))

    async def verify():
        backend = RetrievalClient(Settings(upstream_api_key=SETTINGS.upstream_api_key, max_response_bytes=1024), transport)
        try:
            with pytest.raises(RetrievalError) as error:
                await backend.search(REQUEST)
            assert error.value.code == "RESPONSE_TOO_LARGE"
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert stream.closed


@pytest.mark.parametrize("search_id", [{}, {"searchId": ""}, {"searchId": 42}])
def test_missing_or_invalid_search_id_warns_and_keeps_results(search_id, caplog):
    body = {"results": [{"ticketId": "example"}]} | search_id

    async def verify():
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(lambda _: httpx.Response(200, json=body)))
        try:
            assert await backend.search(REQUEST) == body
        finally:
            await backend.aclose()

    asyncio.run(verify())
    assert "missing a valid searchId" in caplog.text


def test_query_logs_are_structured_and_never_include_queries_or_secrets(caplog):
    caplog.set_level("INFO", logger="zendesk_kg_mcp.retrieval")
    replies = iter([httpx.Response(201, json=payload("first")), httpx.Response(429, text="private upstream body")])

    async def verify():
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(lambda _: next(replies)))
        try:
            await backend.search(REQUEST)
            await backend.search(REQUEST, exclude_attempted_only=True)
            with pytest.raises(RetrievalError):
                await backend.search(REQUEST, force_refresh=True)
        finally:
            await backend.aclose()

    asyncio.run(verify())
    logs = [json.loads(record.message) for record in caplog.records if record.name == "zendesk_kg_mcp.retrieval"]
    for log in logs:
        assert log.pop("elapsed_ms") >= 0
    assert logs == [
        {"top_k": 2, "result_count": 1, "upstream_status": 201, "error_code": None, "cached": False},
        {"top_k": 2, "result_count": 0, "upstream_status": None, "error_code": None, "cached": True},
        {"top_k": 2, "result_count": 0, "upstream_status": 429, "error_code": "UPSTREAM_RATE_LIMITED", "cached": False},
    ]
    for marker in (REQUEST.query, SETTINGS.api_key.get_secret_value(), SETTINGS.upstream_api_key.get_secret_value(),
        "private upstream body"):
        assert marker not in caplog.text

"""End-to-end resilience over real sockets: the real app under uvicorn, a fake SigNoz.

These pin the outcomes behind two production incidents: the service got stuck
while SigNoz was slow, and it was restarted because /health depended on SigNoz.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
import uvicorn

from fake_signoz import PROBE_SQL, FakeSigNoz

API_KEY = "x" * 32
AUTH_HEADER = {"Authorization": f"Bearer {API_KEY}"}


class _Server(uvicorn.Server):
    # Leave signal handling to pytest.
    @contextlib.contextmanager
    def capture_signals(self):
        yield


@contextlib.asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    """Run the app with uvicorn in this event loop on a free port; yield its base URL."""
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", lifespan="on",
        # A regression that leaves a request running must fail the test, not hang it.
        timeout_graceful_shutdown=2,
    )
    server = _Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("uvicorn exited before it started")
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@pytest.fixture
async def fake() -> AsyncIterator[FakeSigNoz]:
    signoz = FakeSigNoz()
    await signoz.start()
    try:
        yield signoz
    finally:
        await signoz.stop()


@pytest.fixture
def make_app(monkeypatch, fake: FakeSigNoz) -> Iterator[Callable[..., Any]]:
    def plain_http_client(max_connections: int = 4) -> httpx.AsyncClient:
        # Ignore the sandbox's proxy variables: the fake listens on loopback.
        return httpx.AsyncClient(
            limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections),
            trust_env=False,
        )

    monkeypatch.setattr("signoz_mcp.app.create_http_client", plain_http_client)

    def build(**overrides: str) -> Any:
        env = {
            "SIGNOZ_MCP_API_KEY": API_KEY,
            "SIGNOZ_URL": fake.url,
            "SIGNOZ_API_KEY": "sn_test",
            "SIGNOZ_MCP_PROBE_INTERVAL_SECONDS": "0.05",
            "SIGNOZ_MCP_PROBE_RETRY_SECONDS": "0.05",
            "SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS": "0.2",
            "SIGNOZ_MCP_TIMEOUT_SECONDS": "1",
            "SIGNOZ_MCP_CACHE_TTL_SECONDS": "0",
            **overrides,
        }
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        from signoz_mcp.app import create_app
        from signoz_mcp.settings import get_settings

        get_settings.cache_clear()
        return create_app()

    yield build

    from signoz_mcp.settings import get_settings

    get_settings.cache_clear()


def _client(base_url: str, **kwargs: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, trust_env=False, **kwargs)


def _sz_run_body(sql: str, request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "sz_run", "arguments": {"args": ["query", sql]}},
    }


async def _sz_run(
    client: httpx.AsyncClient, sql: str = "SELECT 2 AS n", request_id: int = 1,
) -> dict[str, Any]:
    response = await client.post("/mcp", headers=AUTH_HEADER, json=_sz_run_body(sql, request_id))
    assert response.status_code == 200
    return response.json()["result"]["structuredContent"]


async def _eventually(
    check: Callable[[], Awaitable[bool]], *, within: float, what: str,
) -> None:
    deadline = time.monotonic() + within
    while not await check():
        if time.monotonic() > deadline:
            pytest.fail(f"not within {within}s: {what}")
        await asyncio.sleep(0.02)


def _query_requests(fake: FakeSigNoz) -> list[dict[str, Any]]:
    return [request for request in fake.requests if request["sql"] != PROBE_SQL]


async def _wait_for_first_probe(client: httpx.AsyncClient) -> None:
    async def probed() -> bool:
        return (await client.get("/ready")).json()["probe"] is not None

    await _eventually(probed, within=2, what="the first probe completes")


async def test_health_stays_ok_while_signoz_hangs_and_calls_fail_fast_once_the_breaker_opens(fake, make_app):
    fake.mode = "hang"
    async with serve(make_app()) as base_url, _client(base_url) as client:
        ended = time.monotonic() + 2
        while time.monotonic() < ended:
            started = time.monotonic()
            health = await client.get("/health")
            elapsed = time.monotonic() - started
            assert health.status_code == 200
            assert health.json()["ok"] is True
            assert elapsed < 0.2
            await asyncio.sleep(0.05)
        assert (await client.get("/ready")).status_code == 503

        async def health_says_open() -> bool:
            return (await client.get("/health")).json()["breaker"] == "open"

        await _eventually(health_says_open, within=1, what="the breaker is open")
        started = time.monotonic()
        result = await _sz_run(client)
        assert time.monotonic() - started < 0.3
        assert result["code"] == "SZ_UNAVAILABLE"

        fake.mode = "ok"

        async def ready() -> bool:
            return (await client.get("/ready")).status_code == 200

        await _eventually(ready, within=1, what="/ready returns 200 after SigNoz recovers")
        result = await _sz_run(client)
        assert result["success"] is True
        assert result["data"] == [{"ok": 1}]


async def test_unreachable_signoz_fails_fast_and_never_fails_health(fake, make_app):
    app = make_app(SIGNOZ_MCP_BREAKER_FAILURES="0")
    await fake.stop()
    async with serve(app) as base_url, _client(base_url) as client:
        started = time.monotonic()
        result = await _sz_run(client)
        assert time.monotonic() - started < 0.5
        assert result["code"] == "SZ_NONZERO"
        assert "Cannot reach SigNoz" in result["error"]

        await _wait_for_first_probe(client)
        for _ in range(5):
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["ok"] is True
            await asyncio.sleep(0.05)
        assert (await client.get("/ready")).status_code == 503


async def test_cloudflare_login_redirect_makes_the_service_not_ready_but_alive(fake, make_app):
    fake.mode = "redirect"
    async with serve(make_app()) as base_url, _client(base_url) as client:
        await _wait_for_first_probe(client)
        ready = await client.get("/ready")
        health = await client.get("/health")
        assert ready.status_code == 503 and "302" in ready.json()["error"] and health.status_code == 200


async def test_gateway_timeout_on_a_query_is_not_retried_and_does_not_open_the_breaker(fake, make_app):
    fake.mode = "gateway_timeout"
    fake.probe_mode = "ok"
    # One miscounted failure would open the breaker.
    app = make_app(SIGNOZ_MCP_BREAKER_FAILURES="1")
    async with serve(app) as base_url, _client(base_url) as client:
        # An ok probe would close a wrongly opened breaker within milliseconds,
        # so watch the breaker's transitions instead of sampling /health.
        breaker_events: list[bool] = []
        app.state.runtime.state.subscribe(breaker_events.append)
        result = await _sz_run(client)
        query_requests = len(_query_requests(fake))
        health = await client.get("/health")
        assert result["code"] == "SZ_TIMEOUT" and query_requests == 1
        assert health.json()["breaker"] == "closed"
        assert breaker_events == []


async def test_wrong_sql_does_not_open_the_breaker(fake, make_app):
    fake.mode = "query_error"
    fake.probe_mode = "ok"
    # One miscounted failure would open the breaker.
    app = make_app(SIGNOZ_MCP_BREAKER_FAILURES="1")
    async with serve(app) as base_url, _client(base_url) as client:
        # Watch transitions: an ok probe would close a wrongly opened breaker at once.
        breaker_events: list[bool] = []
        app.state.runtime.state.subscribe(breaker_events.append)
        results = [await _sz_run(client, request_id=i) for i in range(5)]
        health = await client.get("/health")
        assert all(r["code"] == "SZ_NONZERO" for r in results) and health.json()["breaker"] == "closed"
        assert "Memory limit exceeded" in results[0]["error"]
        assert breaker_events == []


async def test_third_concurrent_call_is_told_the_service_is_busy(fake, make_app):
    fake.mode = "slow"
    fake.slow_seconds = 0.3
    # Probes answer at once so the slow queries cannot trip the breaker through them.
    fake.probe_mode = "ok"
    app = make_app(SIGNOZ_MCP_MAX_CONCURRENT_RUNS="1", SIGNOZ_MCP_QUEUE_LIMIT="1")
    async with serve(app) as base_url, _client(base_url) as client:
        results = await asyncio.gather(*(
            _sz_run(client, f"SELECT {n} AS n", request_id=n) for n in range(3)
        ))
        assert sorted(str(r.get("code")) for r in results) == ["None", "None", "SZ_BUSY"]


async def test_caller_disconnect_stops_the_upstream_query(fake, make_app):
    fake.mode = "hang"
    fake.probe_mode = "ok"
    app = make_app(SIGNOZ_MCP_TIMEOUT_SECONDS="30")
    async with serve(app) as base_url, _client(base_url) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/mcp", headers=AUTH_HEADER, json=_sz_run_body("SELECT 2 AS n"), timeout=0.3)

        async def stopped() -> bool:
            health = (await client.get("/health")).json()
            return fake.dropped >= 1 and health["running"] == 0

        await _eventually(stopped, within=1, what="the upstream query is dropped and its slot freed")
        assert len(_query_requests(fake)) == 1


async def test_long_call_keeps_the_connection_alive_with_heartbeats(fake, make_app):
    fake.mode = "slow"
    fake.slow_seconds = 0.45
    # Probes answer at once so the slow queries cannot trip the breaker through them.
    fake.probe_mode = "ok"
    app = make_app(SIGNOZ_MCP_HEARTBEAT_SECONDS="0.1")
    async with serve(app) as base_url, _client(base_url) as client:
        streamed = await client.post(
            "/mcp", json=_sz_run_body("SELECT 2 AS n"),
            headers={**AUTH_HEADER, "Accept": "application/json, text/event-stream"},
        )
        assert streamed.status_code == 200
        assert streamed.headers["content-type"].startswith("text/event-stream")
        assert streamed.text.count(": ping") >= 2
        events = [block for block in streamed.text.split("\n\n") if block.startswith("event: message")]
        assert len(events) == 1
        data = next(line for line in events[0].splitlines() if line.startswith("data: "))
        message = json.loads(data.removeprefix("data: "))
        assert message["result"]["structuredContent"]["success"] is True

        plain = await client.post(
            "/mcp", json=_sz_run_body("SELECT 2 AS n"),
            headers={**AUTH_HEADER, "Accept": "application/json"},
        )
        assert plain.status_code == 200
        assert plain.headers["content-type"].startswith("application/json")
        assert plain.json()["result"]["structuredContent"]["success"] is True

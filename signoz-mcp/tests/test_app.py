from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient


AUTH_HEADER = {"Authorization": "Bearer " + "x" * 32}


def _app(
    monkeypatch,
    *,
    max_concurrent_runs: str = "4",
    cache_ttl_seconds: str = "300",
    cache_max_entries: str = "128",
    singleflight_enabled: str = "true",
):
    monkeypatch.setenv("SIGNOZ_MCP_API_KEY", "x" * 32)
    monkeypatch.setenv("SIGNOZ_MCP_MAX_CONCURRENT_RUNS", max_concurrent_runs)
    monkeypatch.setenv("SIGNOZ_MCP_CACHE_TTL_SECONDS", cache_ttl_seconds)
    monkeypatch.setenv("SIGNOZ_MCP_CACHE_MAX_ENTRIES", cache_max_entries)
    monkeypatch.setenv("SIGNOZ_MCP_CACHEABLE_COMMANDS", "services,schema")
    monkeypatch.setenv("SIGNOZ_MCP_SINGLEFLIGHT_ENABLED", singleflight_enabled)
    monkeypatch.setenv("SIGNOZ_URL", "https://signoz.example.com")
    monkeypatch.setenv("SIGNOZ_API_KEY", "sn_test")

    from signoz_mcp.settings import get_settings

    get_settings.cache_clear()
    from signoz_mcp.app import create_app

    return create_app()


def _client(monkeypatch):
    return TestClient(_app(monkeypatch))


async def _call_sz(client: httpx.AsyncClient, request_id: object, args: list[str]) -> dict:
    response = await client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": "sz_run",
                "arguments": {"args": args},
            },
        },
    )
    assert response.status_code == 200
    return response.json()["result"]["structuredContent"]


def test_mcp_rejects_missing_bearer_token(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 401


def test_mcp_initialize_and_tools_list(monkeypatch):
    client = _client(monkeypatch)
    headers = AUTH_HEADER

    init_response = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    tools_response = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )

    assert init_response.status_code == 200
    assert init_response.json()["result"]["capabilities"]["tools"] == {}
    tools = tools_response.json()["result"]["tools"]
    tools_by_name = {tool["name"]: tool for tool in tools}
    assert tools_by_name["sz_run"]["inputSchema"]["required"] == ["args"]
    assert {
        "signoz_list_services",
        "signoz_get_trace_details",
        "signoz_list_metrics",
        "signoz_get_field_keys",
        "signoz_get_field_values",
        "signoz_search_logs",
        "signoz_aggregate_logs",
        "signoz_search_traces",
        "signoz_aggregate_traces",
        "signoz_query_metrics",
    } <= tools_by_name.keys()
    assert not any(
        name.startswith(("signoz_create_", "signoz_update_", "signoz_delete_"))
        for name in tools_by_name
    )


@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_args"),
    [
        (
            "signoz_list_services",
            {"timeRange": "2h", "environment": "production", "limit": 7},
            ["services", "--hours", "2", "--limit", "7", "--env", "production"],
        ),
        (
            "signoz_get_trace_details",
            {"traceId": "a" * 32, "timeRange": "6h", "limit": 500},
            None,
        ),
        (
            "signoz_list_metrics",
            {"searchText": "k8s.pod.cpu", "timeRange": "30m", "limit": 10},
            None,
        ),
    ],
)
def test_mcp_structured_read_tools_build_safe_sz_calls(
    monkeypatch,
    tool_name,
    arguments,
    expected_args,
):
    client = _client(monkeypatch)
    captured = []

    async def fake_run_sz(args, settings, **kwargs):
        captured.append(args)
        return {"success": True, "data": [{"ok": True}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": f"call-{tool_name}",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["isError"] is False
    assert len(captured) == 1
    args = captured[0]
    if expected_args is not None:
        assert args == expected_args
    elif tool_name == "signoz_get_trace_details":
        assert args[0] == "query"
        assert "signoz_traces.distributed_signoz_index_v3" in args[1]
        assert "trace_id = '" + "a" * 32 + "'" in args[1]
        assert args[-2:] == ["--hours", "6"]
    else:
        assert args[0] == "query"
        assert "signoz_metrics.distributed_time_series_v4" in args[1]
        assert "k8s.pod.cpu" in args[1]
        assert args[-2:] == ["--hours", "0.5"]


def test_mcp_trace_details_rejects_invalid_trace_id_before_query(monkeypatch):
    client = _client(monkeypatch)

    async def fake_run_sz(args, settings, **kwargs):
        raise AssertionError("run_sz should not be called for invalid trace id")

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": "bad-trace",
            "method": "tools/call",
            "params": {
                "name": "signoz_get_trace_details",
                "arguments": {"traceId": "not-a-trace-id"},
            },
        },
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "BAD_ARGUMENTS"


def test_mcp_accepts_initialized_notification(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
            "params": {},
        },
    )

    assert response.status_code == 202
    assert response.text == ""


def test_mcp_ping(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
    )

    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_mcp_unknown_method_returns_jsonrpc_error(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + "x" * 32},
        json={"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 4
    assert body["error"]["code"] == -32601


def test_mcp_tool_call_runs_sz(monkeypatch):
    client = _client(monkeypatch)

    async def fake_run_sz(args, settings, **kwargs):
        assert args == ["errors", "--env", "production"]
        assert settings.signoz_api_key == "sn_test"
        return {"success": True, "data": [{"body": "boom"}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": "call-1",
            "method": "tools/call",
            "params": {
                "name": "sz_run",
                "arguments": {"args": ["errors", "--env", "production"]},
            },
        },
    )

    body = response.json()
    assert response.status_code == 200
    assert body["id"] == "call-1"
    assert body["result"]["isError"] is False
    assert body["result"]["structuredContent"]["data"] == [{"body": "boom"}]


def test_mcp_tool_call_rejects_bad_args(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "sz_run", "arguments": {"args": "query SELECT 1"}},
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "BAD_ARGUMENTS"


@pytest.mark.asyncio
async def test_sse_endpoint_advertises_mcp_endpoint(monkeypatch):
    from signoz_mcp.settings import get_settings
    app = _app(monkeypatch)
    route = next(r for r in app.routes if r.path == "/sse")
    response = await route.endpoint(
        authorization=AUTH_HEADER["Authorization"],
        x_mcp_endpoint=None,
        settings=get_settings(),
    )
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert await anext(response.body_iterator) == "event: endpoint\ndata: /signoz-mcp/mcp\n\n"
    await response.body_iterator.aclose()



@pytest.mark.asyncio
async def test_mcp_services_call_uses_cache(monkeypatch):
    app = _app(monkeypatch, cache_ttl_seconds="60")
    calls = 0

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        return {"success": True, "data": {"args": args, "call": calls}}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await _call_sz(client, "cache-1", ["services"])
        second = await _call_sz(client, "cache-2", ["services"])

    assert calls == 1
    assert first == second


@pytest.mark.asyncio
async def test_mcp_does_not_cache_failed_results(monkeypatch):
    app = _app(monkeypatch, cache_ttl_seconds="60")
    calls = 0

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"success": False, "code": "SZ_NONZERO", "error": "bad"}
        return {"success": True, "data": {"args": args, "call": calls}}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await _call_sz(client, "cache-fail-1", ["services", "--env", "prod"])
        second = await _call_sz(client, "cache-fail-2", ["services", "--env", "prod"])

    assert calls == 2
    assert first["success"] is False
    assert second["success"] is True


@pytest.mark.asyncio
async def test_mcp_cache_is_bounded(monkeypatch):
    app = _app(monkeypatch, cache_ttl_seconds="60", cache_max_entries="2")
    calls = 0

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        return {"success": True, "data": {"args": args, "call": calls}}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _call_sz(client, "cache-bound-1", ["services", "--env", "a"])
        await _call_sz(client, "cache-bound-2", ["services", "--env", "b"])
        await _call_sz(client, "cache-bound-3", ["services", "--env", "c"])
        await _call_sz(client, "cache-bound-4", ["services", "--env", "a"])

    assert calls == 4


@pytest.mark.asyncio
async def test_mcp_singleflights_identical_concurrent_calls(monkeypatch):
    app = _app(monkeypatch, cache_ttl_seconds="0")
    calls = 0

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"success": True, "data": {"args": args}}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first, second = await asyncio.gather(
            _call_sz(client, "sf-1", ["query", "SELECT 1"]),
            _call_sz(client, "sf-2", ["query", "SELECT 1"]),
        )

    assert calls == 1
    assert first == second


@pytest.mark.asyncio
async def test_mcp_limits_concurrent_sz_runs(monkeypatch):
    app = _app(monkeypatch, max_concurrent_runs="2", cache_ttl_seconds="0")
    active = 0
    max_active = 0
    lock = asyncio.Lock()

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal active, max_active
        async with lock:
            active += 1
            max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        async with lock:
            active -= 1
        return {"success": True, "data": {"args": args}}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        results = await asyncio.gather(
            *[
                _call_sz(client, f"limit-{i}", ["query", f"SELECT {i}"])
                for i in range(5)
            ]
        )

    assert len(results) == 5
    assert max_active <= 2


# ---- compatibility, help, absolute windows, chunking -------------------------

SOURCE_MCP_SQL = (
    "SELECT resources_string['container.image.tag'] AS image_tag, count() AS log_count "
    "FROM signoz_logs.distributed_logs_v2 WHERE timestamp >= {start_ns} "
    "AND resources_string['k8s.deployment.name'] = 'dify-api' GROUP BY image_tag"
)


def _tools_call(client, name, arguments, request_id=1):
    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    return response.json()["result"]


def test_source_mcp_query_contract_and_lifespan_pool(monkeypatch):
    from signoz_mcp import sz_query

    requests = []
    created = []

    def query_range(request):
        if _is_probe(request):
            return httpx.Response(200, json=_PROBE_OK)
        requests.append(request)
        rows = [{"data": {"image_tag": "1.2.3", "log_count": 42}}]
        return httpx.Response(200, json={"data": {"result": [{"list": rows}]}})

    def create_client(max_connections):
        # SIGNOZ_MCP_MAX_CONCURRENT_RUNS=4 queries plus one connection kept for the probe.
        assert max_connections == 5
        client = httpx.AsyncClient(transport=httpx.MockTransport(query_range))
        created.append(client)
        return client

    monkeypatch.setattr("signoz_mcp.app.create_http_client", create_client)
    monkeypatch.setattr(sz_query.time, "time", lambda: 1_790_000_000)
    with TestClient(_app(monkeypatch)) as client:
        result = _tools_call(client, "sz_run", {"args": ["query", SOURCE_MCP_SQL, "--hours", "3"]})
        _tools_call(client, "sz_run", {"args": ["schema"]})
        assert len(created) == 1 and not created[0].is_closed

    assert len(requests) == 2 and created[0].is_closed
    assert result["isError"] is False
    expected = {"success": True, "data": [{"image_tag": "1.2.3", "log_count": 42}]}
    assert result["content"][0]["text"] == json.dumps(expected, ensure_ascii=False)
    assert result["structuredContent"] == expected
    body = json.loads(requests[0].content)
    sql = body["compositeQuery"]["chQueries"]["A"]["query"]
    assert f"timestamp >= {(1_790_000_000 - 3 * 3600) * 1_000_000_000} " in sql
    assert body["end"] == 1_790_000_000 * 1000


def _app_with_signoz(monkeypatch, handler):
    created: list[httpx.AsyncClient] = []

    def create_client(max_connections):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        created.append(client)
        return client

    monkeypatch.setattr("signoz_mcp.app.create_http_client", create_client)
    return _app(monkeypatch), created


PROBE_SQL = "SELECT 1 AS ok"
_PROBE_OK = {"data": {"result": [{"list": [{"data": {"ok": 1}}]}]}}


def _is_probe(request) -> bool:
    return json.loads(request.content)["compositeQuery"]["chQueries"]["A"]["query"] == PROBE_SQL


def _fast_probes(monkeypatch):
    monkeypatch.setenv("SIGNOZ_MCP_PROBE_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("SIGNOZ_MCP_PROBE_RETRY_SECONDS", "0.02")


def _poll(client, path, status, timeout=2.0):
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(path)
        if response.status_code == status or time.monotonic() >= deadline:
            return response
        time.sleep(0.01)


def test_health_stays_ok_and_instant_while_signoz_times_out(monkeypatch):
    _fast_probes(monkeypatch)
    probes = []

    def query_range(request):
        probes.append(request)
        raise httpx.ReadTimeout("no answer", request=request)

    app, _ = _app_with_signoz(monkeypatch, query_range)
    responses, durations = [], []
    with TestClient(app) as client:
        assert _poll(client, "/ready", 503).json()["code"] == "SZ_TIMEOUT"
        for _ in range(5):
            started = time.monotonic()
            responses.append(client.get("/health"))
            durations.append(time.monotonic() - started)

    assert probes  # SigNoz really was failing while /health answered.
    assert all(r.status_code == 200 and r.json()["ok"] is True for r in responses)
    assert responses[-1].json()["signoz"] == "failing"
    assert max(durations) < 0.2


def test_ready_reports_the_last_probe(monkeypatch):
    _fast_probes(monkeypatch)
    requests = []
    failing = False

    def query_range(request):
        requests.append(request)
        if failing:
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json=_PROBE_OK)

    app, _ = _app_with_signoz(monkeypatch, query_range)
    with TestClient(app) as client:
        ready = _poll(client, "/ready", 200)
        assert ready.status_code == 200
        body = ready.json()
        assert body["ok"] is True and body["signoz"] == "ok" and body["probe"]["kind"] == "ok"
        assert {"breaker", "running", "queued", "client_rebuilds"} <= body.keys()
        assert requests and all(_is_probe(r) for r in requests)
        assert requests[0].headers["SIGNOZ-API-KEY"] == "sn_test"

        failing = True
        not_ready = _poll(client, "/ready", 503)
        assert not_ready.status_code == 503
        body = not_ready.json()
        assert body["ok"] is False and body["code"] == "SZ_TIMEOUT" and body["error"]
        assert body["probe"]["code"] == "SZ_TIMEOUT"


def test_ready_reports_starting_before_the_first_probe_result(monkeypatch):
    released = False

    async def query_range(request):
        while not released:
            await asyncio.sleep(0.01)
        return httpx.Response(200, json=_PROBE_OK)

    app, _ = _app_with_signoz(monkeypatch, query_range)
    with TestClient(app) as client:
        response = client.get("/ready")
        released = True

    assert response.status_code == 503
    assert response.json()["code"] == "STARTING" and response.json()["probe"] is None


def test_probe_request_uses_the_probe_timeout(monkeypatch):
    requests = []

    def query_range(request):
        requests.append(request)
        return httpx.Response(200, json=_PROBE_OK)

    app, _ = _app_with_signoz(monkeypatch, query_range)
    with TestClient(app) as client:
        assert _poll(client, "/ready", 200).status_code == 200

    probe = requests[0]
    assert _is_probe(probe)
    assert probe.extensions["timeout"] == {"connect": 5, "read": 5, "write": 5, "pool": 5}


def test_failing_probes_rebuild_the_client(monkeypatch):
    _fast_probes(monkeypatch)
    attempts = 0

    def query_range(request):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise httpx.PoolTimeout("pool exhausted", request=request)
        return httpx.Response(200, json=_PROBE_OK)

    app, created = _app_with_signoz(monkeypatch, query_range)
    with TestClient(app) as client:
        ready = _poll(client, "/ready", 200)
        health = client.get("/health").json()

    assert ready.status_code == 200
    assert health["client_rebuilds"] == 1
    assert len(created) == 2 and created[0].is_closed


def test_health_and_ready_without_signoz_credentials(monkeypatch):
    # The image smoke test starts the container with synthetic MCP credentials only.
    from signoz_mcp.settings import get_settings

    def query_range(request):
        raise AssertionError("nothing may query SigNoz without SIGNOZ_API_KEY")

    app, _ = _app_with_signoz(monkeypatch, query_range)
    monkeypatch.setenv("SIGNOZ_API_KEY", "")
    get_settings.cache_clear()
    with TestClient(app) as client:
        assert app.state.runtime.prober is None
        health = client.get("/health")
        ready = client.get("/ready")

    assert health.status_code == 200 and health.json()["ok"] is True and health.json()["signoz"] == "unconfigured"
    assert ready.status_code == 503 and ready.json()["code"] == "NOT_CONFIGURED"


def test_health_fails_only_for_faults_a_restart_can_fix(monkeypatch):
    def query_range(request):
        return httpx.Response(200, json=_PROBE_OK)

    app, _ = _app_with_signoz(monkeypatch, query_range)
    response = TestClient(app).get("/health")  # No lifespan, so no client.
    assert response.status_code == 503
    assert response.json()["code"] == "NO_CLIENT"

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        async def kill_the_loop():
            app.state.runtime.prober.task.cancel()
            await asyncio.sleep(0)

        client.portal.call(kill_the_loop)
        response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False, "code": "PROBE_STOPPED", "error": "SigNoz probe loop stopped",
    }


@pytest.mark.parametrize("args", [["--help"], ["help"], ["services", "--help"]])
def test_sz_run_help_returns_command_list_without_running_sz(monkeypatch, args):
    client = _client(monkeypatch)

    async def fake_run_sz(args, settings, **kwargs):
        raise AssertionError("help must not spawn sz")

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    result = _tools_call(client, "sz_run", {"args": args})

    assert result["isError"] is False
    names = [command["name"] for command in result["structuredContent"]["data"]["commands"]]
    assert names == (["services"] if args[0] == "services" else ["errors", "traceback", "query", "schema", "services"])


def test_sz_run_tool_description_lists_commands(monkeypatch):
    client = _client(monkeypatch)
    response = client.post(
        "/mcp", headers=AUTH_HEADER, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}

    description = tools["sz_run"]["description"]
    for name in ("errors", "traceback", "query <SQL>", "schema", "services"):
        assert name in description
    assert "--start ISO" in description


def test_sz_run_unsupported_command_explains_alternatives(monkeypatch):
    client = _client(monkeypatch)

    result = _tools_call(client, "sz_run", {"args": ["drop"]})

    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "BAD_ARGUMENTS"
    assert "query" in result["structuredContent"]["error"]


def test_structured_tool_accepts_absolute_window_and_echoes_utc(monkeypatch):
    client = _client(monkeypatch)
    captured = []

    async def fake_run_sz(args, settings, **kwargs):
        captured.append(args)
        return {"success": True, "data": [{"value": 3}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    result = _tools_call(
        client,
        "signoz_aggregate_logs",
        {"start": "2026-10-01T08:00:00+08:00", "end": "2026-10-01T06:00:00"},
    )

    assert result["isError"] is False
    assert captured[0][-4:] == ["--start", "2026-10-01T00:00:00Z", "--end", "2026-10-01T06:00:00Z"]
    assert result["structuredContent"]["window"]["start"] == "2026-10-01T00:00:00Z"
    assert result["structuredContent"]["window"]["end"] == "2026-10-01T06:00:00Z"


def test_structured_tool_rejects_reversed_window(monkeypatch):
    client = _client(monkeypatch)

    result = _tools_call(
        client, "signoz_search_logs", {"start": "2026-10-02T00:00:00Z", "end": "2026-10-01T00:00:00Z"}
    )

    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "BAD_ARGUMENTS"
    assert "earlier" in result["structuredContent"]["error"]


def test_long_aggregate_is_chunked_through_the_app(monkeypatch):
    client = _client(monkeypatch)
    calls = []

    async def fake_run_sz(args, settings, **kwargs):
        calls.append(args)
        return {"success": True, "data": [{"value": 1}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)

    result = _tools_call(
        client,
        "signoz_aggregate_logs",
        {"start": "2026-10-01T00:00:00Z", "end": "2026-10-31T00:00:00Z", "deployment": "dify-api-oltp"},
    )

    assert result["isError"] is False
    assert len(calls) == 30
    assert result["structuredContent"]["data"] == [{"value": 30}]
    assert result["structuredContent"]["chunking"]["chunks"] == 30


def test_every_signoz_tool_is_annotated_read_only(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/mcp",
        headers=AUTH_HEADER,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    tools = response.json()["result"]["tools"]
    assert "sz_run" in {tool["name"] for tool in tools}
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True, tool["name"]
        assert tool["annotations"]["destructiveHint"] is False, tool["name"]


@pytest.mark.parametrize("content", [b'{', b'"\xff"'])
def test_mcp_returns_jsonrpc_parse_error(monkeypatch, content):
    response = _client(monkeypatch).post("/mcp", headers=AUTH_HEADER, content=content)
    assert response.status_code == 200
    assert response.json()["id"] is None
    assert response.json()["error"]["code"] == -32700


@pytest.mark.parametrize("endpoint", ["/mcp\nevent: injected", "/mcp\rdata: injected"])
def test_sse_rejects_header_injection(monkeypatch, endpoint):
    response = _client(monkeypatch).get("/sse", headers={**AUTH_HEADER, "X-MCP-Endpoint": endpoint})
    assert response.status_code == 400


def test_mcp_uses_constant_time_bearer_comparison(monkeypatch):
    import hmac

    real_compare = hmac.compare_digest
    captured = []

    def compare(actual, expected):
        captured.append((actual, expected))
        return real_compare(actual, expected)

    monkeypatch.setattr("signoz_mcp.app.hmac.compare_digest", compare)
    response = _client(monkeypatch).post("/mcp", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401
    assert captured == [(b"Bearer wrong", AUTH_HEADER["Authorization"].encode())]


async def test_chunk_history_is_singleflight_cached_and_expires(monkeypatch):
    from collections import Counter
    from datetime import datetime, timezone

    monkeypatch.setenv("SIGNOZ_MCP_HISTORY_CACHE_TTL_SECONDS", "0.3")
    fake_now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("signoz_mcp.executor.utc_now", lambda: fake_now)
    cfg = _app(monkeypatch)
    calls = Counter()
    clients = []

    async def query_range(request):
        if _is_probe(request):
            return httpx.Response(200, json=_PROBE_OK)
        body = json.loads(request.content)
        calls[body["start"]] += 1
        assert 0 < request.extensions["timeout"]["read"] <= 90
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"data": {"result": [{"list": [{"data": {"value": 1}}]}]}})

    def create_client(max_connections):
        client = httpx.AsyncClient(transport=httpx.MockTransport(query_range))
        clients.append(client)
        return client

    monkeypatch.setattr("signoz_mcp.app.create_http_client", create_client)
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "signoz_aggregate_logs", "arguments": {"timeRange": "3d"}},
    }
    async with cfg.router.lifespan_context(cfg):
        transport = httpx.ASGITransport(app=cfg)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async def call():
                result = await client.post("/mcp", headers=AUTH_HEADER, json=request)
                assert result.json()["result"]["structuredContent"]["data"] == [{"value": 4}]

            await asyncio.gather(call(), call())
            assert [count for _, count in sorted(calls.items())] == [2, 1, 1, 2]
            await call()
            assert [count for _, count in sorted(calls.items())] == [3, 1, 1, 3]
            await asyncio.sleep(0.31)
            await call()
            assert [count for _, count in sorted(calls.items())] == [4, 2, 2, 4]
    assert len(clients) == 1 and clients[0].is_closed


async def test_oversized_field_values_shard_is_returned_but_not_cached(monkeypatch):
    from collections import Counter
    from datetime import datetime, timezone

    monkeypatch.setenv("SIGNOZ_MCP_CACHE_MAX_ENTRY_BYTES", "100")
    monkeypatch.setattr(
        "signoz_mcp.executor.utc_now", lambda: datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
    )
    app = _app(monkeypatch)
    calls = Counter()
    large_value = "数" * 30

    async def fake_run_sz(args, settings, **kwargs):
        start = args[args.index("--start") + 1]
        calls[start] += 1
        value = large_value if start == "2026-10-31T00:00:00Z" else "small"
        return {"success": True, "data": [{"value": value, "count": 1}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "signoz_get_field_values",
            "arguments": {
                "signal": "logs", "name": "test.value", "fieldContext": "attribute", "timeRange": "3d",
            },
        },
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(2):
            response = await client.post("/mcp", headers=AUTH_HEADER, json=request)
            assert response.status_code == 200
            result = response.json()["result"]["structuredContent"]
            assert result["success"] is True, result
            assert result["data"] == [{"value": "small", "count": 3}, {"value": large_value, "count": 1}]

    assert calls == {
        "2026-10-30T12:00:00Z": 2,
        "2026-10-31T00:00:00Z": 2,
        "2026-11-01T00:00:00Z": 1,
        "2026-11-02T00:00:00Z": 2,
    }


async def test_history_cache_evicts_least_recently_used_by_bytes(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    payload = {"success": True, "data": ["x" * 60]}
    size = len(json.dumps(payload, separators=(",", ":")).encode())
    settings = Settings(SIGNOZ_MCP_CACHE_MAX_TOTAL_BYTES=2 * size, SIGNOZ_MCP_CACHE_MAX_ENTRIES=5)
    runtime = _QueryRuntime()
    calls = []

    async def fake_run_sz(args, settings, **kwargs):
        calls.append(args[-1])
        return payload

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    for label in ("a", "b", "a", "c", "a", "b"):
        assert await runtime.run(["query", label], settings, historical=True) == payload
        assert runtime.cache_bytes <= 2 * size

    assert calls == ["a", "b", "c", "b"]
    assert runtime.cache_bytes == 2 * size


async def test_cache_bytes_track_concurrent_replacement_and_expiry(monkeypatch):
    from types import SimpleNamespace

    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    now = 0.0
    monkeypatch.setattr("signoz_mcp.app.time", SimpleNamespace(monotonic=lambda: now))
    settings = Settings(SIGNOZ_MCP_HISTORY_CACHE_TTL_SECONDS=10, SIGNOZ_MCP_SINGLEFLIGHT_ENABLED=False)
    runtime = _QueryRuntime()
    first_started = asyncio.Event()
    unblock_first = asyncio.Event()

    async def fake_run_sz(args, settings, **kwargs):
        if args[-1] == "a" and not first_started.is_set():
            first_started.set()
            await unblock_first.wait()
            return {"success": True, "data": ["longer"]}
        return {"success": True, "data": ["small"]}

    def size(payload):
        return len(json.dumps(payload, separators=(",", ":")).encode())

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    first = asyncio.create_task(runtime.run(["query", "a"], settings, historical=True))
    await first_started.wait()
    small = await runtime.run(["query", "a"], settings, historical=True)
    assert runtime.cache_bytes == size(small)
    unblock_first.set()
    larger = await first
    assert runtime.cache_bytes == size(larger)
    assert await runtime.run(["query", "a"], settings, historical=True) == larger

    await runtime.run(["query", "b"], settings, historical=True)
    now = 5.0
    await runtime.run(["query", "c"], settings, historical=True)
    assert runtime.cache_bytes == size(larger) + 2 * size(small)
    now = 10.0
    assert await runtime.run(["query", "a"], settings, historical=True) == small
    assert runtime.cache_bytes == 2 * size(small)
    assert [key[-1] for key in runtime.cache] == ["c", "a"]
    runtime.clear_cache()
    assert (len(runtime.cache), runtime.cache_bytes) == (0, 0)


@pytest.mark.parametrize(("entry_bytes", "total_bytes", "cached"), [
    (0, 100, False), (100, 0, False), (31, 100, False), (100, 31, False), (32, 32, True),
])
async def test_cache_byte_limits_include_utf8_and_accept_exact_boundary(monkeypatch, entry_bytes, total_bytes, cached):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    monkeypatch.setenv("SIGNOZ_MCP_CACHE_MAX_ENTRY_BYTES", str(entry_bytes))
    monkeypatch.setenv("SIGNOZ_MCP_CACHE_MAX_TOTAL_BYTES", str(total_bytes))
    settings = Settings()
    runtime = _QueryRuntime()
    calls = 0
    payload = {"success": True, "data": "测试"}  # 32 bytes in compact UTF-8 JSON.

    async def fake_run_sz(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        return payload

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    for _ in range(2):
        assert await runtime.run(["query", "a"], settings, historical=True) == payload

    assert calls == (1 if cached else 2)
    assert runtime.cache_bytes == (32 if cached else 0)


async def test_queue_time_is_charged_to_the_call_deadline(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.deadline import Deadline
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    settings = Settings(SIGNOZ_MCP_MAX_CONCURRENT_RUNS=1)
    started = asyncio.Event()
    observed = []

    async def fake_run(args, settings, **kwargs):
        observed.append(kwargs["timeout"])
        if args == ["services"]:
            started.set()
            await asyncio.sleep(0.05)
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    first = asyncio.create_task(runtime.run(["services"], settings))
    await started.wait()
    deadline = Deadline(3)
    await runtime.run(["query", "SELECT 1"], settings, deadline=deadline, kind="piece")
    await first
    assert observed[0] == settings.timeout_seconds and 0 < observed[1] < 3
    assert deadline.queue_seconds > 0


async def _occupy_the_only_slot(runtime, settings, release: asyncio.Event) -> asyncio.Task:
    started = asyncio.Event()

    async def blocker(timeout):
        started.set()
        await release.wait()
        return {"success": True, "data": []}

    task = asyncio.create_task(
        runtime.scheduler_for(settings).run(blocker, _deadline(60), query_timeout=60),
    )
    await started.wait()
    return task


def _deadline(seconds, **kwargs):
    from signoz_mcp.deadline import Deadline

    return Deadline(seconds, **kwargs)


async def test_single_calls_get_one_deadline_for_queue_and_query(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    settings = Settings(SIGNOZ_MCP_MAX_CONCURRENT_RUNS=1, SIGNOZ_MCP_TIMEOUT_SECONDS=90)
    observed = []

    async def fake_run(args, settings, **kwargs):
        observed.append(kwargs["timeout"])
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    release = asyncio.Event()
    blocker = await _occupy_the_only_slot(runtime, settings, release)
    asyncio.get_running_loop().call_later(0.3, release.set)
    result = await runtime.run(["query", "SELECT 1"], settings, deadline=_deadline(2))
    await blocker
    assert result["success"] is True
    (observed_timeout,) = observed
    assert observed_timeout <= 1.75


async def test_single_call_that_never_starts_reports_total_timeout(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    settings = Settings(SIGNOZ_MCP_MAX_CONCURRENT_RUNS=1, SIGNOZ_MCP_QUEUE_LIMIT=4)

    async def fake_run(args, settings, **kwargs):
        raise AssertionError("the query must never start")

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    release = asyncio.Event()
    blocker = await _occupy_the_only_slot(runtime, settings, release)
    try:
        result = await runtime.run(["query", "SELECT 1"], settings, deadline=_deadline(0.2))
    finally:
        release.set()
        await blocker
    assert result["code"] == "SZ_TOTAL_TIMEOUT"


@pytest.mark.parametrize(("kind", "code"), [
    ("raw", "SZ_TIMEOUT"), ("tool", "SZ_TIMEOUT"), ("piece", "SZ_TOTAL_TIMEOUT"),
])
async def test_a_query_cut_by_the_deadline(monkeypatch, kind, code):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    now = 0.0
    deadline = _deadline(5, clock=lambda: now)
    runtime = _QueryRuntime()

    async def fake_run(args, settings, **kwargs):
        nonlocal now
        now = 6.0
        return {"success": False, "code": "SZ_TIMEOUT", "error": "t"}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    result = await runtime.run(["query", "SELECT 1"], Settings(), deadline=deadline, kind=kind)
    assert result["code"] == code


async def test_single_calls_retry_a_connection_failure_once(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    calls = 0

    async def fake_run(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"success": False, "code": "SZ_NONZERO", "error": "x", "retryable": True}
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    result = await runtime.run(["query", "SELECT 1"], Settings(), deadline=_deadline(5))
    assert result["success"] and calls == 2


async def test_full_queue_reaches_the_caller_as_sz_busy(monkeypatch):
    monkeypatch.setenv("SIGNOZ_MCP_QUEUE_LIMIT", "0")
    app = _app(monkeypatch, max_concurrent_runs="1", cache_ttl_seconds="0")

    async def fake_run_sz(args, settings, **kwargs):
        await asyncio.sleep(0.1)
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        results = await asyncio.gather(
            _call_sz(client, "busy-1", ["query", "SELECT 1"]),
            _call_sz(client, "busy-2", ["query", "SELECT 2"]),
        )

    codes = [result.get("code") for result in results]
    # str(None) sorts before "SZ_BUSY"; None is the call that succeeded.
    assert sorted(codes, key=str) == [None, "SZ_BUSY"]


# ---- transport: budgets, event streams, shared flights ------------------------

STREAM_ACCEPT = "application/json, text/event-stream"


async def _post_sz(client: httpx.AsyncClient, accept: str, args: list[str]) -> httpx.Response:
    return await client.post(
        "/mcp",
        headers={**AUTH_HEADER, "Accept": accept},
        json={
            "jsonrpc": "2.0", "id": "t-1", "method": "tools/call",
            "params": {"name": "sz_run", "arguments": {"args": args}},
        },
    )


@pytest.mark.parametrize(("accept", "expected"), [(STREAM_ACCEPT, 90), ("application/json", 50)])
async def test_budget_depends_on_whether_the_caller_accepts_an_event_stream(monkeypatch, accept, expected):
    app = _app(monkeypatch, cache_ttl_seconds="0")
    observed = []

    async def fake_run_sz(args, settings, **kwargs):
        observed.append(kwargs["timeout"])
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await _post_sz(client, accept, ["query", "SELECT 1"])

    assert response.status_code == 200
    (observed_timeout,) = observed
    assert expected - 1 < observed_timeout <= expected


async def test_long_tool_call_streams_the_same_result_as_the_json_path(monkeypatch):
    monkeypatch.setenv("SIGNOZ_MCP_HEARTBEAT_SECONDS", "0.05")
    app = _app(monkeypatch, cache_ttl_seconds="0")

    async def fake_run_sz(args, settings, **kwargs):
        await asyncio.sleep(0.15)
        return {"success": True, "data": [{"text": "中文"}]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run_sz)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sse = await _post_sz(client, STREAM_ACCEPT, ["query", "SELECT 1"])
        plain = await _post_sz(client, "application/json", ["query", "SELECT 1"])

    assert sse.status_code == 200 and sse.headers["content-type"].startswith("text/event-stream")
    assert ": ping\n\n" in sse.text
    data_lines = [line[len("data: "):] for line in sse.text.split("\n") if line.startswith("data: ")]
    sse_final_message = json.loads(data_lines[-1])
    assert plain.headers["content-type"].startswith("application/json")
    json_response = plain.json()
    assert sse_final_message["id"] == json_response["id"] == "t-1"
    assert sse_final_message["result"]["structuredContent"] == json_response["result"]["structuredContent"]


async def _joined_flight(monkeypatch, joiner_seconds: float):
    """Start a query with a long deadline, then join it with a short one; return the pieces."""
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    settings = Settings()
    release = asyncio.Event()
    started = asyncio.Event()
    flight_cancelled = asyncio.Event()
    calls = 0

    async def fake_run(args, settings, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            flight_cancelled.set()
            raise
        return {"success": True, "data": ["shared"]}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    first = asyncio.create_task(runtime.run(["query", "SELECT 1"], settings, deadline=_deadline(30)))
    await started.wait()
    joined_at = time.monotonic()
    try:
        second = await asyncio.wait_for(
            runtime.run(["query", "SELECT 1"], settings, deadline=_deadline(joiner_seconds)), timeout=3,
        )
    except TimeoutError:
        release.set()
        await first
        raise
    waited = time.monotonic() - joined_at
    return first, second, waited, release, flight_cancelled, lambda: calls


async def test_a_joiner_waits_no_longer_than_its_own_deadline(monkeypatch):
    first, second, waited, release, _, calls = await _joined_flight(monkeypatch, 1.2)
    assert waited < 1.5
    assert second == {"success": False, "code": "SZ_TIMEOUT", "error": "sz timed out after 1.2s"}
    assert not first.done()
    release.set()
    assert await first == {"success": True, "data": ["shared"]}
    assert calls() == 1


async def test_a_timed_out_joiner_does_not_cancel_the_flight(monkeypatch):
    first, second, _, release, flight_cancelled, _ = await _joined_flight(monkeypatch, 0.2)
    assert second["code"] == "SZ_TIMEOUT"
    await asyncio.sleep(0.05)
    assert not flight_cancelled.is_set() and not first.done()
    release.set()
    assert (await first)["success"] is True
    assert not flight_cancelled.is_set()


async def test_a_joining_piece_reports_total_timeout(monkeypatch):
    from signoz_mcp.app import _QueryRuntime
    from signoz_mcp.settings import Settings

    runtime = _QueryRuntime()
    settings = Settings()
    release = asyncio.Event()
    started = asyncio.Event()

    async def fake_run(args, settings, **kwargs):
        started.set()
        await release.wait()
        return {"success": True, "data": []}

    monkeypatch.setattr("signoz_mcp.app.run_sz", fake_run)
    args = ["query", "SELECT 1"]
    first = asyncio.create_task(runtime.run(args, settings, deadline=_deadline(30), historical=True, kind="piece"))
    await started.wait()
    try:
        second = await asyncio.wait_for(
            runtime.run(args, settings, deadline=_deadline(0.2), historical=True, kind="piece"), timeout=3,
        )
    finally:
        release.set()
    await first
    assert second == {"success": False, "code": "SZ_TOTAL_TIMEOUT", "error": "No time left to query SigNoz"}

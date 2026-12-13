from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from signoz_mcp.http_client import RebuildingClient
from signoz_mcp.settings import Settings
from signoz_mcp.sz_runner import run_sz, validate_sql


SETTINGS = Settings(
    SIGNOZ_MCP_API_KEY="mcp_synthetic", SIGNOZ_API_KEY="sn_test",
    SIGNOZ_URL="https://signoz.example.invalid", SIGNOZ_MCP_TIMEOUT_SECONDS=10,
)


def _signoz(handler) -> RebuildingClient:
    return RebuildingClient(lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("command", ["services", "errors", "traceback", "query", "schema"])
async def test_run_sz_queries_sig_noz_in_process(command):
    def query_range(request):
        assert request.url == "https://signoz.example.invalid/api/v4/query_range"
        assert request.headers["SIGNOZ-API-KEY"] == "sn_test"
        assert "mcp_synthetic" not in str(request.headers)
        # Waiting for a pooled connection has its own short cap, separate from slow queries.
        assert request.extensions["timeout"] == {"connect": 5, "read": 8, "write": 8, "pool": 5}
        body = json.loads(request.content)
        assert body["compositeQuery"]["panelType"] == ("graph" if command == "query" else "list")
        sql = body["compositeQuery"]["chQueries"]["A"]["query"]
        if command in {"services", "errors", "traceback"}:
            assert f"ts_bucket_start >= {body['start'] // 1000 - 1800}" in sql
            assert f"ts_bucket_start <= {body['end'] // 1000}" in sql
        return httpx.Response(200, json={"data": {"result": [{"list": [{"data": {"n": 1}}]}]}})

    args = ["query", "SELECT 1", "--panel", "graph"] if command == "query" else [command]
    async with _signoz(query_range) as client:
        assert await run_sz(args, SETTINGS, client=client, timeout=8) == {
            "success": True, "data": [{"n": 1}],
        }


@pytest.mark.parametrize("status, retryable", [(403, False), (502, True)])
async def test_run_sz_reports_http_failures(status, retryable):
    async with _signoz(lambda req: httpx.Response(status, text="query failed")) as client:
        result = await run_sz(["query", "SELECT 1"], SETTINGS, client=client)
    assert result["code"] == "SZ_NONZERO"
    assert "query failed" in result["error"]
    assert result.get("retryable", False) is retryable


@pytest.mark.parametrize("exception, code", [(httpx.ReadTimeout, "SZ_TIMEOUT"), (httpx.ConnectError, "SZ_NONZERO")])
async def test_run_sz_reports_transport_failures(exception, code):
    def query_range(request):
        assert request.extensions["timeout"]["connect"] == request.extensions["timeout"]["read"] == 0.2
        raise exception("unreachable")

    async with _signoz(query_range) as client:
        result = await run_sz(["services"], SETTINGS, client=client, timeout=0.2)
    assert result["code"] == code
    assert result.get("retryable", False) is (exception is httpx.ConnectError)


async def test_exhausted_connection_pool_is_reported_separately_from_query_timeouts():
    request_seen = asyncio.Event()
    release = asyncio.Event()

    async def slow_signoz(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        request_seen.set()
        await release.wait()
        body = b'{"data":{"result":[]}}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(slow_signoz, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    settings = Settings(
        SIGNOZ_API_KEY="sn_test", SIGNOZ_URL=f"http://127.0.0.1:{port}",
        SIGNOZ_MCP_TIMEOUT_SECONDS=10, SIGNOZ_MCP_POOL_TIMEOUT_SECONDS=0.2,
    )

    def one_connection() -> httpx.AsyncClient:
        return httpx.AsyncClient(limits=httpx.Limits(max_connections=1), trust_env=False)

    async with server, RebuildingClient(one_connection) as client:
        slow = asyncio.create_task(run_sz(["services"], settings, client=client))
        await request_seen.wait()
        started = time.monotonic()
        result = await run_sz(["services"], settings, client=client)
        waited = time.monotonic() - started
        release.set()
        assert (await slow)["success"]

    assert result["code"] == "SZ_POOL_TIMEOUT"
    assert "pool" in result["error"]
    assert result["retryable"] is True
    assert waited < 2


@pytest.mark.parametrize("args", ["query SELECT 1", ["services", "--he"], ["services", "--hours", "yesterday"]])
async def test_run_sz_rejects_bad_args(args):
    with pytest.raises(ValueError):
        await run_sz(args, SETTINGS, client=None)


@pytest.mark.parametrize("sql", [
    "DROP TABLE important",
    "-- comment\nDROP TABLE important",
    "SELECT 1; DROP TABLE important",
    "SELECT 1 INTO /* comment */ OUTFILE '/tmp/leak'",
    "WITH 1 AS n INSERT INTO some_table SELECT n",
])
def test_run_sz_rejects_non_read_only_raw_sql(sql):
    with pytest.raises(ValueError, match="read-only"):
        validate_sql(sql)


@pytest.mark.parametrize("function", ["URL", "`remote`", '"s3"', "file", "remoteSecure", "s3Cluster"])
def test_run_sz_rejects_external_table_functions(function):
    # Keep the invalid call inert and offline. Validation happens before any request.
    with pytest.raises(ValueError, match="table function"):
        validate_sql(f"/* leading comment */ SELECT * FROM {function} /* comment */ ()")


def test_run_sz_allows_comments_and_string_literals_in_safe_queries():
    validate_sql("-- heading\n/* comment */ SELECT '; url(' AS text, 1 /* remote( */")


async def test_run_sz_rejects_unsafe_schema_table_name():
    with pytest.raises(ValueError, match="table"):
        await run_sz(["schema", "logs; DROP TABLE x"], SETTINGS, client=None)


async def test_help_needs_no_client():
    assert (await run_sz(["help", "services"], SETTINGS, client=None))["success"]


async def test_raw_query_with_leading_comment_reaches_sig_noz():
    sql = "-- report heading\nSELECT 1"

    def query_range(request):
        assert json.loads(request.content)["compositeQuery"]["chQueries"]["A"]["query"] == sql
        return httpx.Response(200, json={"data": {"result": []}})

    async with _signoz(query_range) as client:
        assert (await run_sz(["query", sql, "--hours", "1"], SETTINGS, client=client))["success"]


async def test_gateway_timeout_is_a_query_timeout_that_is_not_retried():
    async with _signoz(lambda req: httpx.Response(504, text="<html>gateway timeout</html>")) as client:
        result = await run_sz(["query", "SELECT 1"], SETTINGS, client=client)
    assert result["code"] == "SZ_TIMEOUT" and "504" in result["error"] and "retryable" not in result


async def test_signoz_error_body_on_5xx_is_not_a_gateway_failure():
    body = {"status": "error", "errorType": "internal", "error": "Memory limit exceeded"}
    async with _signoz(lambda req: httpx.Response(500, json=body)) as client:
        result = await run_sz(["query", "SELECT 1"], SETTINGS, client=client)
    assert result["code"] == "SZ_NONZERO" and "Memory limit exceeded" in result["error"]
    assert "retryable" not in result


async def test_html_with_status_200_is_bad_json():
    async with _signoz(lambda req: httpx.Response(200, text="<html>challenge</html>")) as client:
        result = await run_sz(["query", "SELECT 1"], SETTINGS, client=client)
    assert result["code"] == "SZ_BAD_JSON"


@pytest.mark.parametrize(("timeout", "header"), [(8, "8"), (8.2, "9")])
async def test_query_requests_carry_the_timeout_header(timeout, header):
    seen = []

    def query_range(request):
        seen.append(request.headers["timeout"])
        return httpx.Response(200, json={"data": {"result": []}})

    async with _signoz(query_range) as client:
        await run_sz(["query", "SELECT 1"], SETTINGS, client=client, timeout=timeout)
    assert seen == [header]


async def test_query_outcomes_reach_the_upstream_state():
    from signoz_mcp.upstream import UpstreamState

    state = UpstreamState(breaker_failures=3)
    async with _signoz(lambda req: httpx.Response(502, text="bad gateway")) as client:
        for _ in range(3):
            await run_sz(["services"], SETTINGS, client=client, state=state)
    assert state.breaker_open


async def test_probe_outcome_sets_readiness():
    from signoz_mcp.sz_runner import probe_sig_noz
    from signoz_mcp.upstream import UpstreamState

    state = UpstreamState()
    async with _signoz(lambda req: httpx.Response(200, json={"data": {"result": []}})) as client:
        await probe_sig_noz(SETTINGS, client=client, state=state)
    assert state.ready


async def test_failed_probe_records_code_and_error_but_not_as_query():
    from signoz_mcp.sz_runner import probe_sig_noz
    from signoz_mcp.upstream import UpstreamState

    state = UpstreamState(breaker_failures=1)
    async with _signoz(lambda req: httpx.Response(200, text="<html>")) as client:
        await probe_sig_noz(SETTINGS, client=client, state=state)
    assert state.probe_failing and not state.breaker_open
    assert state.snapshot()["probe"]["code"] == "SZ_BAD_JSON"


LIMIT_ON = SETTINGS.model_copy(update={"server_side_limit": True})


async def _sent_sql(args, settings, **kwargs):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["compositeQuery"]["chQueries"]["A"]["query"])
        return httpx.Response(200, json={"data": {"result": [{"list": [{"data": {"n": 1}}]}]}})

    async with _signoz(handler) as client:
        await run_sz(args, settings, client=client, **kwargs)
    return seen[0]


async def test_server_side_limit_is_off_by_default():
    sql = await _sent_sql(["services"], SETTINGS, timeout=8)
    assert "max_execution_time" not in sql


@pytest.mark.parametrize(("args", "generated"), [(["services"], False), (["query", "SELECT 1"], True)])
async def test_server_side_limit_bounds_sql_the_service_wrote(args, generated):
    sql = await _sent_sql(args, LIMIT_ON, timeout=8.2, generated=generated)
    assert sql.endswith(" SETTINGS max_execution_time = 9")


async def test_server_side_limit_never_touches_caller_sql():
    sql = await _sent_sql(["query", "SELECT 1"], LIMIT_ON, timeout=8, generated=False)
    assert sql == "SELECT 1"

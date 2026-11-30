from __future__ import annotations

import json

import httpx
import pytest

from signoz_mcp.settings import Settings
from signoz_mcp.sz_runner import run_sz, validate_sql


SETTINGS = Settings(
    SIGNOZ_MCP_API_KEY="mcp_synthetic", SIGNOZ_API_KEY="sn_test",
    SIGNOZ_URL="https://signoz.example.invalid", SIGNOZ_MCP_TIMEOUT_SECONDS=10,
)


@pytest.mark.parametrize("command", ["services", "errors", "traceback", "query", "schema"])
async def test_run_sz_queries_sig_noz_in_process(command):
    def query_range(request):
        assert request.url == "https://signoz.example.invalid/api/v4/query_range"
        assert request.headers["SIGNOZ-API-KEY"] == "sn_test"
        assert "mcp_synthetic" not in str(request.headers)
        assert request.extensions["timeout"] == {"connect": 5, "read": 8, "write": 8, "pool": 8}
        body = json.loads(request.content)
        assert body["compositeQuery"]["panelType"] == ("graph" if command == "query" else "list")
        sql = body["compositeQuery"]["chQueries"]["A"]["query"]
        if command in {"services", "errors", "traceback"}:
            assert f"ts_bucket_start >= {body['start'] // 1000 - 1800}" in sql
            assert f"ts_bucket_start <= {body['end'] // 1000}" in sql
        return httpx.Response(200, json={"data": {"result": [{"list": [{"data": {"n": 1}}]}]}})

    args = ["query", "SELECT 1", "--panel", "graph"] if command == "query" else [command]
    async with httpx.AsyncClient(transport=httpx.MockTransport(query_range)) as client:
        assert await run_sz(args, SETTINGS, client=client, timeout=8) == {
            "success": True, "data": [{"n": 1}],
        }


@pytest.mark.parametrize("status, retryable", [(403, False), (502, True)])
async def test_run_sz_reports_http_failures(status, retryable):
    transport = httpx.MockTransport(lambda req: httpx.Response(status, text="query failed"))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await run_sz(["query", "SELECT 1"], SETTINGS, client=client)
    assert result["code"] == "SZ_NONZERO"
    assert "query failed" in result["error"]
    assert result.get("retryable", False) is retryable


@pytest.mark.parametrize("exception, code", [(httpx.ReadTimeout, "SZ_TIMEOUT"), (httpx.ConnectError, "SZ_NONZERO")])
async def test_run_sz_reports_transport_failures(exception, code):
    def query_range(request):
        assert request.extensions["timeout"]["connect"] == request.extensions["timeout"]["read"] == 0.2
        raise exception("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(query_range)) as client:
        result = await run_sz(["services"], SETTINGS, client=client, timeout=0.2)
    assert result["code"] == code
    assert result.get("retryable", False) is (exception is httpx.ConnectError)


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

    async with httpx.AsyncClient(transport=httpx.MockTransport(query_range)) as client:
        assert (await run_sz(["query", sql, "--hours", "1"], SETTINGS, client=client))["success"]

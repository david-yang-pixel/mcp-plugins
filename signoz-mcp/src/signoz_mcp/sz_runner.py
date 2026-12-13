from __future__ import annotations

import asyncio
import math
import re
from dataclasses import replace
from collections.abc import Iterator
from typing import Any

import httpx

from .http_client import RebuildingClient
from .settings import Settings
from .sz_commands import ALLOWED_COMMANDS, help_payload
from .sz_query import DEFAULT_URL, Query, build_parser, build_query, time_window
from .upstream import Kind, UpstreamState, classify_exception, classify_response


_ALLOWED_COMMANDS = ALLOWED_COMMANDS
_READ_ONLY_SQL_START = {"select", "with", "show", "describe", "explain"}
_SCHEMA_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_SQL_TOKEN = re.compile(
    r"\s+|(?:--|#)[^\r\n]*|'(?:\\.|''|[^'\\])*'"
    r'|`(?:\\.|``|[^`\\])*`|"(?:\\.|""|[^"\\])*"|[a-zA-Z_][\w$]*|.',
    re.DOTALL,
)
_BLOCK_DELIMITER = re.compile(r"/\*|\*/")
_EXTERNAL_TABLE_FUNCTIONS = {
    "url", "urlcluster", "remote", "remotesecure", "s3", "s3cluster", "file", "filecluster",
    "hdfs", "hdfscluster", "azureblobstorage", "azureblobstoragecluster", "gcs",
    "mysql", "postgresql", "mongodb", "sqlite", "jdbc", "odbc", "cluster", "clusterallreplicas",
    "executable", "iceberg", "deltalake", "input", "tablefunction",
}


def _sql_tokens(sql: str) -> Iterator[str]:
    pos = 0
    while pos < len(sql):
        if sql.startswith("/*", pos):
            depth = 1
            for delimiter in _BLOCK_DELIMITER.finditer(sql, pos + 2):
                depth += 1 if delimiter[0] == "/*" else -1
                if depth == 0:
                    pos = delimiter.end()
                    break
            else:
                raise ValueError("raw SQL contains an unterminated comment")
            continue
        match = _SQL_TOKEN.match(sql, pos)
        assert match is not None
        pos = match.end()
        token = match[0]
        if token.isspace() or token.startswith(("--", "#")):
            continue
        if token[0] in "'`\"" and len(token) == 1:
            raise ValueError("raw SQL contains an unterminated string or identifier")
        yield token.lower()


def validate_sql(sql: str) -> None:
    tokens = list(_sql_tokens(sql))
    if not tokens or tokens[0] not in _READ_ONLY_SQL_START or ";" in tokens:
        raise ValueError("raw SQL must be a single read-only query")
    for token, following in zip(tokens, tokens[1:]):
        if (token, following) in {("into", "outfile"), ("insert", "into")}:
            raise ValueError("raw SQL must be a single read-only query")
        if following != "(":
            continue
        name = token
        if name.startswith(('`', '"')):
            name = re.sub(r"\\(.)", r"\1", name[1:-1])
        if name in _EXTERNAL_TABLE_FUNCTIONS:
            raise ValueError(f"raw SQL cannot use the {name} table function")


def _validate_args(args: Any) -> list[str]:
    if not isinstance(args, list) or not args:
        raise ValueError("args must be a non-empty string array")
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError("args must contain only strings")
        if "\x00" in arg:
            raise ValueError("args must not contain null bytes")
        if len(arg) > 65536:
            raise ValueError("individual args must not exceed 65536 characters")

    command = args[0]
    if command not in _ALLOWED_COMMANDS:
        raise ValueError(
            f"unsupported sz command: {command}; supported: "
            f"{', '.join(sorted(_ALLOWED_COMMANDS))}; pass [\"help\"] for usage"
        )
    if command == "query":
        if len(args) < 2:
            raise ValueError("query requires SQL")
        validate_sql(args[1])
    if command == "schema" and len(args) >= 2 and not _SCHEMA_TABLE_RE.fullmatch(args[1]):
        raise ValueError("schema table name is invalid")
    return args


def create_http_client(max_connections: int = 4) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=max_connections, max_keepalive_connections=max_connections,
        ),
        headers={"User-Agent": "sz-cli/1.0 (curl-compatible)", "Accept": "application/json"},
    )


def _failure(code: str, error: str, *, retryable: bool = False) -> dict[str, Any]:
    result = {"success": False, "code": code, "error": error}
    if retryable:
        result["retryable"] = True
    return result


def _report(
    state: UpstreamState | None, probe: bool, kind: Kind, result: dict[str, Any],
    *, connect_timeout: bool = False,
) -> dict[str, Any]:
    """Record one outcome on the upstream state and pass the result through."""
    if state is not None:
        if probe:
            state.record_probe(kind, code=result.get("code"), error=result.get("error"))
        else:
            state.record_query(kind, connect_timeout=connect_timeout)
    return result


async def query_sig_noz(
    query: Query, *, client: RebuildingClient, url: str, api_key: str, timeout: float,
    pool_timeout: float = 5.0, state: UpstreamState | None = None, probe: bool = False,
) -> dict[str, Any]:
    if not api_key:
        return _failure("SZ_NONZERO", "SIGNOZ_API_KEY env is required")
    # Waiting for a pooled connection gets its own short cap, so an exhausted
    # pool fails fast as SZ_POOL_TIMEOUT instead of looking like a slow query.
    pool_timeout = min(pool_timeout, timeout)
    async with client.lease() as http:
        try:
            async with asyncio.timeout(timeout):
                response = await http.post(
                    f"{url.rstrip('/')}/api/v4/query_range",
                    headers={"SIGNOZ-API-KEY": api_key, "timeout": str(math.ceil(timeout))},
                    json={
                        "start": query.start_ms,
                        "end": query.end_ms,
                        "step": 60,
                        "compositeQuery": {
                            "queryType": "clickhouse_sql",
                            "panelType": query.panel_type,
                            "chQueries": {"A": {"name": "A", "query": query.sql, "disabled": False}},
                        },
                    },
                    timeout=httpx.Timeout(timeout, connect=min(5.0, timeout), pool=pool_timeout),
                )
        except httpx.PoolTimeout as exc:
            client.record(http, timed_out=True)
            return _report(state, probe, classify_exception(exc), _failure(
                "SZ_POOL_TIMEOUT",
                f"no free SigNoz connection within {pool_timeout:g}s: the HTTP connection pool is exhausted",
                retryable=True,
            ))
        except (TimeoutError, httpx.TimeoutException) as exc:
            client.record(http, timed_out=True)
            connect_timeout = isinstance(exc, httpx.ConnectTimeout)
            return _report(state, probe, classify_exception(exc), _failure(
                "SZ_TIMEOUT", f"sz timed out after {timeout:g}s", retryable=connect_timeout,
            ), connect_timeout=connect_timeout)
        except httpx.RequestError as exc:
            return _report(state, probe, classify_exception(exc), _failure(
                "SZ_NONZERO", f"Cannot reach SigNoz: {type(exc).__name__}",
                retryable=isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)),
            ))
        except httpx.InvalidURL:
            return _failure("SZ_NONZERO", "SIGNOZ_URL is invalid")
        client.record(http, timed_out=False)

    kind = classify_response(response)
    if kind == "timeout":
        return _report(state, probe, kind, _failure(
            "SZ_TIMEOUT", f"SigNoz timed out the query (HTTP {response.status_code})",
        ))
    if kind in ("rejected", "gateway") and not response.is_success:
        return _report(state, probe, kind, _failure(
            "SZ_NONZERO", f"HTTP {response.status_code} from SigNoz: {response.text[:1500]}",
            retryable=kind == "gateway",
        ))
    return _report(state, probe, kind, _parse_result(response))


def _parse_result(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
        if data.get("status") == "error":
            message = data.get("error") or data.get("data") or data
            return _failure("SZ_NONZERO", f"SigNoz query error: {str(message)[:1500]}")
        results = (data.get("data") or {}).get("result") or []
        rows = (results[0].get("list") or []) if results else []
        return {"success": True, "data": [row.get("data", {}) for row in rows]}
    except (ValueError, AttributeError, TypeError, KeyError):
        return _failure("SZ_BAD_JSON", "SigNoz returned an invalid query response")


async def run_sz(
    args: Any, settings: Settings, *, client: RebuildingClient | None, timeout: float | None = None,
    state: UpstreamState | None = None, generated: bool = False,
) -> dict[str, Any]:
    help_result = help_payload(args)
    if help_result is not None:
        return help_result
    argv = _validate_args(args)
    if argv[0] == "query":
        # Treat SQL beginning with a line comment as the positional argument.
        argv = [argv[0], *argv[2:], "--", argv[1]]
    parsed = build_parser(cli_help=False).parse_args(argv)
    query = build_query(parsed, settings.max_window_days)
    if client is None:
        raise RuntimeError("SigNoz HTTP client is outside its application lifespan")
    effective_timeout = settings.timeout_seconds if timeout is None else timeout
    if settings.server_side_limit and (argv[0] != "query" or generated):
        # Let ClickHouse stop work the caller has abandoned; never applied to caller-written SQL.
        query = replace(query, sql=f"{query.sql} SETTINGS max_execution_time = {math.ceil(effective_timeout)}")
    return await query_sig_noz(
        query,
        client=client,
        url=settings.signoz_url or DEFAULT_URL,
        api_key=settings.signoz_api_key.strip(),
        timeout=effective_timeout,
        pool_timeout=settings.pool_timeout_seconds,
        state=state,
    )


HEALTH_SQL = "SELECT 1 AS ok"


async def probe_sig_noz(
    settings: Settings, *, client: RebuildingClient, state: UpstreamState | None = None,
) -> dict[str, Any]:
    """Run SELECT 1 through the shared client for the background probe.

    The outcome feeds readiness (/ready), client rebuilds and the circuit breaker;
    it never affects /health.
    """
    _, _, start_ms, end_ms = time_window(0.05)
    return await query_sig_noz(
        Query(HEALTH_SQL, start_ms, end_ms, "list", "health"),
        client=client,
        url=settings.signoz_url or DEFAULT_URL,
        api_key=settings.signoz_api_key.strip(),
        timeout=settings.probe_timeout_seconds,
        pool_timeout=settings.pool_timeout_seconds,
        state=state,
        probe=True,
    )

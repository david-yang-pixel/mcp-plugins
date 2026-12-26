"""Core read-only DB gateway execution logic."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from db_gateway import pg_pool, query_cache, schema_info
from db_gateway.pg_pool import (
    pool_settings_from_config,
    run_metadata_queries,
    run_metadata_query,
    run_pool_query,
)
from db_gateway.postgres import (
    PsqlResult,
    PsqlSafetyError,
    TeleportAuthExpired,
    audit_log,
    rows_to_csv,
    run_psql,
    sql_has_top_level_order_by,
    validate_read_only_sql,
)
from db_gateway.sql_text import SqlLexError, referenced_tables, tokenize
from db_gateway.teleport_cli import TshTimeout, classify_failure
from db_gateway.teleport_session import SESSION
from db_gateway.tsh_daemons import (
    TshDaemonError,
    TshDaemonTimeout,
    ensure_tunnel,
    tunnel_daemon,
    tunnel_spec,
)

try:
    from db_gateway.log import get_logger
    logger = get_logger(module="db_gateway.core")
except Exception:  # pragma: no cover
    import logging as _logging
    logger = _logging.getLogger("db_gateway.core")  # type: ignore[assignment]


_DB_KEY_TO_ATTR = {
    "prod": "db_prod",
    "billing": "db_billing",
    "plugin": "db_plugin",
    "knowledgefs": "db_knowledgefs",
}

_DB_KEY_TO_PORT_ATTR = {
    "prod": "port_prod",
    "billing": "port_billing",
    "plugin": "port_plugin",
    "knowledgefs": "port_knowledgefs",
}

# Budget for logging in (if needed) and starting a self-managed tunnel on a request.
TUNNEL_PREPARE_TIMEOUT_SECONDS = 40.0


def _database_disabled(cfg: Any, database_key: str) -> str | None:
    """Error text when the key exists but is switched off (only knowledgefs can be)."""
    if database_key != "knowledgefs":
        return None
    kfs = getattr(getattr(cfg, "teleport_tools", None), "knowledgefs", None)
    if getattr(kfs, "enabled", False) is True:
        return None
    return "knowledgefs 未启用（teleport_tools.knowledgefs.enabled=false）"


_TUNNEL_LABELS = {"knowledgefs": "KnowledgeFS"}


async def _prepare_database(
    cfg: Any, database_key: str, deadline: float | None = None,
) -> tuple[int | None, tuple[str, str] | None]:
    """The local port to query ``database_key`` on: ``(port, None)`` or ``(None, (code, error))``.

    With a ``teleport_db`` configured (always for knowledgefs) db-gateway runs the
    tunnel itself and the port is its fixed tunnel port; otherwise it is the
    static port of a tunnel outside db-gateway (the host tsh-proxy-* containers).
    """
    if tunnel_spec(cfg, database_key) is None:
        return int(getattr(cfg.postgres, _DB_KEY_TO_PORT_ATTR[database_key], cfg.postgres.port)), None
    label = _TUNNEL_LABELS.get(database_key, database_key)
    daemon = tunnel_daemon(database_key)
    starts = daemon.starts
    prepare_deadline = time.monotonic() + TUNNEL_PREPARE_TIMEOUT_SECONDS
    if deadline is not None:
        prepare_deadline = min(deadline, prepare_deadline)
    try:
        async with asyncio.timeout(prepare_deadline - time.monotonic()):
            port = await ensure_tunnel(cfg, database_key, prepare_deadline)
            if starts and daemon.starts != starts:
                # Every pooled connection went through the previous process.
                await pg_pool.MANAGER.drain_port(port, f"{database_key} tunnel restarted")
        return port, None
    except TeleportAuthExpired as e:
        return None, ("TELEPORT_EXPIRED", str(e))
    except TimeoutError:
        return None, ("QUERY_TIMEOUT", f"{label} 隧道准备超过请求时间预算")
    except (TshDaemonTimeout, TshTimeout) as e:
        return None, ("QUERY_ERROR", f"{label} 隧道启动超时，稍后重试：{str(e)[:400]}")
    except TshDaemonError as e:
        classified = await classify_failure(cfg, str(e)[:600])
        if isinstance(classified, TeleportAuthExpired):
            return None, ("TELEPORT_EXPIRED", str(classified))
        return None, ("QUERY_ERROR", f"{label} 隧道启动失败：{classified}")
    except Exception as e:
        return None, ("QUERY_ERROR", f"{label} 隧道启动失败：{e}")

_VALID_FORMATS = ("csv", "json")
_DEFAULT_COUNT_TIMEOUT_SECONDS = 5.0
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 35
_DEFAULT_RESPONSE_BYTES = 512 * 1024
_DEFAULT_CELL_CHARS = 4096
_MAX_RESPONSE_BYTES = 1024 * 1024

_QUERY_STATE_LOCK = asyncio.Lock()
_QUERY_LIMITERS: dict[tuple[str, int, int], asyncio.Semaphore] = {}
_INFLIGHT_QUERIES: dict[tuple[Any, ...], asyncio.Task[PsqlResult]] = {}

# Index hints appended to QUERY_TIMEOUT errors: every user index of a database,
# fetched with one cheap pg_indexes query and refreshed at most once per hour.
_INDEX_CACHE_TTL_SECONDS = 3600.0
# After a failed fetch, do not retry for this long (a burst of timeouts must not
# turn into a burst of catalog queries against a struggling database).
_INDEX_CACHE_FAILURE_BACKOFF_SECONDS = 60.0
_INDEX_HINT_STATEMENT_TIMEOUT_SECONDS = 2.0
_INDEX_HINT_TOTAL_BUDGET_SECONDS = 5.0
_INDEX_HINT_MAX_CHARS = 4000
_INDEX_CACHE: dict[tuple[Any, ...], tuple[float, list[list[Any]]]] = {}
_INDEX_CACHE_FAILED_AT: dict[tuple[Any, ...], float] = {}
_INDEX_CACHE_LOCKS: dict[tuple[Any, ...], asyncio.Lock] = {}

_SCHEMA_STATEMENT_TIMEOUT_SECONDS = 15.0
_SCHEMA_CACHE_TTL_SECONDS = 600
_SCHEMA_CACHE_MAX_ENTRIES = 512
_SCHEMA_CACHE: OrderedDict[tuple[Any, ...], tuple[float, list[list[Any]], list[list[Any]]]] = OrderedDict()

@dataclass
class GatewayQueryResult:
    success: bool
    csv: str = ""
    row_count: int = 0
    elapsed_ms: int = 0
    truncated: bool = False
    truncated_by_bytes: bool = False
    code: str = ""
    error: str | None = None
    format: str = "csv"
    columns: list[str] = field(default_factory=list)
    rows: list[list[str | None]] | None = None
    column_types: list[str] | None = None
    total_rows: int | None = None
    has_more: bool = False
    next_offset: int | None = None
    offset: int = 0
    limit: int | None = None
    warnings: list[str] = field(default_factory=list)
    timing_ms: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "success": self.success,
            "format": self.format,
            "csv": self.csv,
            "row_count": self.row_count,
            "total_rows": self.total_rows,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
            "next_offset": self.next_offset,
            "truncated": self.truncated,
            "truncated_by_bytes": self.truncated_by_bytes,
            "columns": self.columns,
            "elapsed_ms": self.elapsed_ms,
            "timing_ms": self.timing_ms,
            "warnings": self.warnings,
            "code": self.code,
            "error": self.error,
        }
        if self.format == "json":
            data["rows"] = self.rows if self.rows is not None else []
            data["column_types"] = self.column_types
        return data


_AUDIT_FILE_NAME = "db_gateway_audit.log"


def _audit_path(cfg: Any) -> Path:
    """``db_gateway.audit_log_dir`` when set, else ``<base_dir>/<state_dir>/logs``."""
    configured = getattr(getattr(cfg, "db_gateway", None), "audit_log_dir", None)
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()) / _AUDIT_FILE_NAME
    return (
        Path(cfg.resources.base_dir)
        / cfg.resources.state_dir
        / "logs"
        / _AUDIT_FILE_NAME
    )


def _cfg_number(obj: Any, name: str, default: float) -> float:
    value = getattr(obj, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return value


def _request_budget(cfg: Any) -> float:
    configured = _cfg_number(
        getattr(cfg, "db_gateway", None), "request_timeout_seconds", _DEFAULT_REQUEST_TIMEOUT_SECONDS,
    )
    return max(0.001, min(configured, 55))


def _parse_int(value: Any, name: str, *, minimum: int) -> int | None:
    """Parse an optional integer argument (accepts JSON numbers or digit strings)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是整数")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{name} 必须是整数")
        value = int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text.lstrip("-").isdigit():
            raise ValueError(f"{name} 必须是整数")
        value = int(text)
    if not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    if value < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}")
    return value


def _parse_bool(value: Any, name: str) -> bool:
    """Optional boolean argument (JSON true/false; also "true"/"false"/1/0)."""
    if value is None or value is False or value is True:
        return bool(value)
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("", "false", "0", "no"):
            return False
        if text in ("true", "1", "yes"):
            return True
    raise ValueError(f"{name} 必须是布尔值 true/false")


def _csv_to_table(csv_text: str) -> tuple[list[str], list[list[str | None]]]:
    """Fallback parser for results that only carry CSV text (no NULL info)."""
    if not csv_text.strip():
        return [], []
    parsed = list(csv.reader(io.StringIO(csv_text)))
    return parsed[0], [list(row) for row in parsed[1:]]


_BYTE_LIMIT_WARNING = "响应达到字节预算，已在行边界截断；用 next_offset 续页"
_WIDE_ROW_WARNING = "本页首行超过字节预算，请减少查询列、降低 max_cell_chars 或提高 max_response_bytes"


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _apply_page_budget(
    page: GatewayQueryResult,
    data: list[list[str | None]],
    *,
    max_cell_chars: int,
    byte_budget: int,
    paging_warning: str,
) -> bool:
    """Fit complete rows using their byte cost in the serialized tool payload."""
    is_json = page.format == "json"
    if not is_json and page.columns:
        page.csv = rows_to_csv(page.columns, [])
    cell_warning = f"部分返回单元格已截断至 max_cell_chars={max_cell_chars} 字符"
    # Reserve space for pagination metadata and warnings before adding any rows.
    worst_case = replace(
        page, row_count=len(data), truncated=True, truncated_by_bytes=True, has_more=True,
        next_offset=page.offset + len(data),
        warnings=[*page.warnings, paging_warning, cell_warning, _BYTE_LIMIT_WARNING, _WIDE_ROW_WARNING],
    )
    remaining = byte_budget - _json_bytes(worst_case.to_json())
    rows: list[list[str | None]] = []
    csv_parts: list[str] = [page.csv]
    cells_truncated = False
    returned = 0
    for row in data:
        clipped = [v[:max_cell_chars] if v is not None else None for v in row]
        if is_json:
            cost = _json_bytes(clipped) + (2 if returned else 0)  # ', ' between rows
        else:
            csv_row = rows_to_csv(clipped, [])
            cost = _json_bytes(csv_row) - 2  # exclude the outer JSON string quotes
        if cost > remaining:
            page.truncated = page.truncated_by_bytes = page.has_more = True
            page.warnings.append(_WIDE_ROW_WARNING if not returned else _BYTE_LIMIT_WARNING)
            break
        remaining -= cost
        cells_truncated |= clipped != row
        returned += 1
        if is_json:
            rows.append(clipped)
        else:
            csv_parts.append(csv_row)
    page.row_count = returned
    page.next_offset = page.offset + returned if page.has_more else None
    page.rows = rows if is_json else None
    page.csv = "" if is_json else "".join(csv_parts)
    if cells_truncated:
        page.warnings.append(cell_warning)
    if page.has_more and paging_warning:
        page.warnings.append(paging_warning)
    return _json_bytes(page.to_json()) <= byte_budget


def _forget_query(key: tuple[Any, ...], task: asyncio.Task[PsqlResult]) -> None:
    if not task.cancelled():
        task.exception()
    if _INFLIGHT_QUERIES.get(key) is task:
        _INFLIGHT_QUERIES.pop(key)


async def execute_gateway_query(
    *,
    cfg: Any,
    database: str,
    sql: str,
    offset: Any = 0,
    limit: Any = None,
    output_format: Any = "csv",
    explain: Any = False,
    count_total: Any = False,
    max_cell_chars: Any = None,
    max_response_bytes: Any = None,
    max_age_ms: Any = None,
) -> GatewayQueryResult:
    """Validate and execute one read-only query page through local DB proxy.

    ``count_total=True``: when the page is full, also count the remaining rows
    (one more round trip, bounded by ``count_timeout_seconds``). Without it
    ``total_rows`` is only set when the result fits in the page.

    ``explain=True``: after the unchanged read-only checks, the gateway runs
    ``EXPLAIN <sql>`` (no ANALYZE, the statement is never executed) and returns
    the plan lines as rows of the ``QUERY PLAN`` column.
    """
    started = time.perf_counter()
    request_budget = _request_budget(cfg)
    deadline = time.monotonic() + request_budget
    sql = (sql or "").strip()
    warnings: list[str] = []

    def elapsed_timing() -> dict[str, float]:
        return {"total_ms": round((time.perf_counter() - started) * 1000, 1)}

    def fail(code: str, error: str, **kw: Any) -> GatewayQueryResult:
        logger.warning(
            "db_gateway_query_failed",
            database=database,
            code=code,
            **kw,
        )
        return GatewayQueryResult(
            success=False,
            code=code,
            error=error,
            format=fmt if fmt in _VALID_FORMATS else "csv",
            warnings=warnings,
            timing_ms=kw.get("timing_ms") or elapsed_timing(),
        )

    fmt = str(output_format or "csv").strip().lower()
    if database not in _DB_KEY_TO_ATTR:
        return fail(
            "UNKNOWN_DATABASE",
            f"unknown database key: {database}. Must be one of {list(_DB_KEY_TO_ATTR)}",
        )
    disabled = _database_disabled(cfg, database)
    if disabled:
        return fail("UNKNOWN_DATABASE", disabled)
    if fmt not in _VALID_FORMATS:
        return fail("INVALID_ARGUMENT", f"format 只支持 {list(_VALID_FORMATS)}，收到: {output_format!r}")
    try:
        explain_plan = _parse_bool(explain, "explain")
        want_count = _parse_bool(count_total, "count_total")
    except ValueError as e:
        return fail("INVALID_ARGUMENT", str(e))

    max_rows = max(1, int(cfg.postgres.max_rows))
    try:
        age_ms = _parse_int(max_age_ms, "max_age_ms", minimum=0) or 0
        if age_ms > query_cache.MAX_AGE_MS:
            raise ValueError(f"max_age_ms 不能超过 {query_cache.MAX_AGE_MS}")
        page_offset = _parse_int(offset, "offset", minimum=0) or 0
        page_limit = _parse_int(limit, "limit", minimum=1)
        cell_chars = _parse_int(max_cell_chars, "max_cell_chars", minimum=1) or _DEFAULT_CELL_CHARS
        byte_budget = _parse_int(max_response_bytes, "max_response_bytes", minimum=4096)
        byte_budget = min(byte_budget or _DEFAULT_RESPONSE_BYTES, _MAX_RESPONSE_BYTES)
    except ValueError as e:
        return fail("INVALID_ARGUMENT", str(e))
    if page_limit is None:
        page_limit = max_rows
    elif page_limit > max_rows:
        warnings.append(f"limit={page_limit} 超过上限 max_rows={max_rows}，已按 {max_rows} 返回")
        page_limit = max_rows

    audit_extra: dict[str, Any] = {"offset": page_offset, "limit": page_limit, "format": fmt}
    if age_ms:
        audit_extra["max_age_ms"] = age_ms
    if explain_plan:
        audit_extra["explain"] = True
    count_budget = 0.0
    count_disabled = False
    if want_count:
        audit_extra["count_total"] = True
        if explain_plan:
            warnings.append("explain=true 时忽略 count_total（执行计划不计数）")
        else:
            count_budget = max(0.0, float(
                _cfg_number(cfg.postgres, "count_timeout_seconds", _DEFAULT_COUNT_TIMEOUT_SECONDS)
            ))
            count_disabled = count_budget <= 0
    audit_file = _audit_path(cfg)

    try:
        body = validate_read_only_sql(sql)
    except PsqlSafetyError as e:
        await audit_log(
            log_path=audit_file,
            database=database,
            sql=sql,
            deadline=deadline, status="REJECTED_SQL_SAFETY",
            error=str(e),
            **audit_extra,
        )
        return fail("SQL_SAFETY_ERROR", f"SQL safety check failed: {e}")

    db_name = getattr(cfg.postgres, _DB_KEY_TO_ATTR[database])
    db_port, prepare_error = await _prepare_database(cfg, database, deadline)
    if prepare_error:
        query_cache.PAGES.clear()
        code, text = prepare_error
        timing = elapsed_timing()
        await audit_log(log_path=audit_file, deadline=deadline, database=database, sql=sql, status=code, error=text,
                  timing_ms=timing, **audit_extra)
        return fail(code, text, timing_ms=timing)

    async def success(page: GatewayQueryResult) -> GatewayQueryResult:
        await audit_log(
            log_path=audit_file, deadline=deadline, database=database, sql=sql,
            status="OK", row_count=page.row_count, elapsed_ms=page.elapsed_ms,
            total_rows=page.total_rows, has_more=page.has_more, timing_ms=page.timing_ms, **audit_extra,
        )
        logger.info(
            "db_gateway_query", database=database, explain=explain_plan, row_count=page.row_count,
            total_rows=page.total_rows, offset=page_offset, limit=page_limit, format=fmt,
            has_more=page.has_more, timing_ms=page.timing_ms,
        )
        return page

    # Keep the default live, including pagination, plans and exact counts. Only
    # opt-in requests can populate this cache. Authentication, validation and
    # tunnel readiness have already run even when the result is reusable.
    cache = query_cache.PAGES
    cache_key = None
    if (age_ms or cache.pages) and not (page_offset or want_count or explain_plan or warnings):
        cache_key = cache.key(cfg, database, db_port, sql, fmt, page_limit, cell_chars, byte_budget)
        if cache_key is not None:
            hit = cache.get(cache_key, age_ms)
            if hit is not None:
                data, age = hit
                data.update(elapsed_ms=0, timing_ms={**elapsed_timing(), "cache_hit": 1, "cache_age_ms": age})
                if _json_bytes(data) <= byte_budget:
                    return await success(GatewayQueryResult(**data))

    error_status = ""
    error_code = ""
    error_text = ""
    try:
        result = await _run_psql_controlled(
            cfg=cfg,
            database_key=database,
            db_name=db_name,
            db_port=db_port,
            sql=body,
            offset=page_offset,
            limit=page_limit,
            describe=(fmt == "json" and not explain_plan),
            explain=explain_plan,
            count_timeout=count_budget, format=fmt, deadline=deadline,
        )
    except PsqlSafetyError as e:
        error_status, error_code, error_text = "REJECTED_SQL_SAFETY", "SQL_SAFETY_ERROR", f"SQL safety check failed: {e}"
    except TeleportAuthExpired as e:
        error_status, error_code, error_text = "TELEPORT_EXPIRED", "TELEPORT_EXPIRED", str(e)
    except asyncio.TimeoutError:
        timeout = cfg.postgres.query_timeout_seconds
        error_status, error_code = "TIMEOUT", "QUERY_TIMEOUT"
        budget = f"（另加 {count_budget:g}s 计数预算）" if count_budget > 0 else " "
        error_text = f"查询超时：超过 {timeout}s{budget}仍未完成，已终止"
        if time.monotonic() >= deadline:
            error_text = f"查询超过 {request_budget:g}s 请求总预算（含隧道准备、排队和执行）"
        error_text += await _timeout_index_hint(
            cfg=cfg, database_key=database, db_name=db_name, db_port=db_port, body=body, deadline=deadline,
        )
    except Exception as e:
        error_status, error_code, error_text = "ERROR", "QUERY_ERROR", str(e)
    if error_code:
        if error_code in ("TELEPORT_EXPIRED", "QUERY_ERROR"):
            cache.clear()
        timing = elapsed_timing()
        await audit_log(
            log_path=audit_file,
            database=database,
            sql=sql,
            deadline=deadline, status=error_status,
            error=error_text,
            timing_ms=timing,
            **audit_extra,
        )
        return fail(error_code, error_text, timing_ms=timing)

    has_more = bool(result.has_more if result.has_more is not None else result.truncated)
    paging_warning = ""
    if not explain_plan and not sql_has_top_level_order_by(body):
        paging_warning = (
            "原查询没有顶层 ORDER BY：分页（offset/next_offset）结果顺序不保证稳定，"
            "请加 ORDER BY（建议包含唯一键）"
        )
        if page_offset > 0:
            warnings.append(paging_warning)
            paging_warning = ""
    if (
        page_offset > 0
        and result.offset_skipped is not None
        and result.offset_skipped < page_offset
    ):
        warnings.append(
            f"offset={page_offset} 超出结果总行数 {result.offset_skipped}，本页无数据"
        )

    total_rows = result.total_rows
    if total_rows is None and count_disabled:
        warnings.append("total_rows 为 null：count_total 未生效，服务端已关闭计数（count_timeout_seconds=0）")
    elif total_rows is None and result.total_rows_note:
        warnings.append(f"total_rows 为 null：{result.total_rows_note}")

    if result.rows is None:
        columns, data_rows = _csv_to_table(result.csv)
        columns = result.columns or columns
    else:
        columns, data_rows = result.columns, result.rows

    timing = dict(result.timing_ms)
    if age_ms:
        timing["cache_hit"] = 0
    timing.update(elapsed_timing())
    page = GatewayQueryResult(
        success=True, elapsed_ms=result.elapsed_ms, truncated=has_more, format=fmt,
        columns=columns, column_types=result.column_types if fmt == "json" else None,
        total_rows=total_rows, has_more=has_more, offset=page_offset, limit=page_limit,
        warnings=warnings, timing_ms=timing,
    )
    if not _apply_page_budget(page, data_rows, max_cell_chars=cell_chars,
                              byte_budget=byte_budget, paging_warning=paging_warning):
        code = "RESPONSE_TOO_LARGE"
        error = "列名或响应元数据超过字节预算，请减少查询列或提高 max_response_bytes"
        await audit_log(log_path=audit_file, deadline=deadline, database=database, sql=sql,
                        status=code, error=error, **audit_extra)
        return fail(code, error)

    if age_ms and cache_key is not None and not page.has_more and not page.warnings:
        # An authorization change or tunnel restart while SQL ran invalidates its result.
        if cache.key(cfg, database, db_port, sql, fmt, page_limit, cell_chars, byte_budget) == cache_key:
            cache.put(cache_key, result.query_started_at, age_ms, page.to_json())
    return await success(page)


async def _run_psql_controlled(
    *,
    cfg: Any,
    database_key: str,
    db_name: str,
    db_port: int,
    sql: str,
    offset: int = 0,
    limit: int | None = None,
    describe: bool = False,
    explain: bool = False,
    count_timeout: float = 0.0,
    format: str = "csv",
    deadline: float | None = None,
) -> PsqlResult:
    max_concurrent = max(1, int(getattr(cfg.postgres, "max_concurrent_queries", 3) or 3))
    singleflight_enabled = bool(getattr(cfg.postgres, "singleflight_enabled", True))
    count_timeout = max(0.0, float(count_timeout or 0))
    run_kwargs: dict[str, Any] = {
        "cfg": cfg,
        "database_key": database_key,
        "db_name": db_name,
        "db_port": db_port,
        "sql": sql,
        "offset": offset,
        "limit": limit,
        "count_timeout": count_timeout,
        "describe": describe,
        "explain": explain,
        "max_concurrent": max_concurrent,
        "format": format,
        "deadline": deadline,
    }
    if not singleflight_enabled:
        return await _run_psql_with_limiter(**run_kwargs)

    # A caller on a renewed session must never populate its cache from an
    # in-flight query started under the previous session or tunnel.
    singleflight_key = (
        id(cfg),
        getattr(SESSION.current(), "generation", None),
        tunnel_daemon(database_key).starts if tunnel_spec(cfg, database_key) else None,
        database_key,
        cfg.postgres.host,
        db_port,
        cfg.postgres.user,
        db_name,
        sql,
        int(cfg.postgres.max_rows),
        offset,
        limit,
        count_timeout,
        describe,
        explain,
        format,
    )
    async with _QUERY_STATE_LOCK:
        task = _INFLIGHT_QUERIES.get(singleflight_key)
        if task is None:
            task = asyncio.create_task(_run_psql_with_limiter(**run_kwargs))
            _INFLIGHT_QUERIES[singleflight_key] = task
            task.add_done_callback(lambda finished: _forget_query(singleflight_key, finished))

    remaining = None if deadline is None else deadline - time.monotonic()
    async with asyncio.timeout(remaining):
        return await asyncio.shield(task)


async def _run_psql_with_limiter(
    *,
    cfg: Any,
    database_key: str,
    db_name: str,
    db_port: int,
    sql: str,
    max_concurrent: int,
    offset: int = 0,
    limit: int | None = None,
    count_timeout: float = 0,
    describe: bool = False,
    explain: bool = False,
    format: str = "csv",
    deadline: float | None = None,
) -> PsqlResult:
    wait_started = time.perf_counter()
    remaining = None if deadline is None else deadline - time.monotonic()
    async with asyncio.timeout(remaining):
        limiter = await _query_limiter(database_key, db_port, max_concurrent)
        async with limiter:
            queue_wait_ms = round((time.perf_counter() - wait_started) * 1000, 1)
            query_started_at = time.monotonic()
            result = await _run_psql_with_retries(
                cfg=cfg, db_name=db_name, db_port=db_port, sql=sql, offset=offset, limit=limit,
                count_timeout=count_timeout, describe=describe, explain=explain,
                database_key=database_key, format=format, deadline=deadline,
            )
    result.query_started_at = query_started_at
    if isinstance(result.timing_ms, dict):
        result.timing_ms["queue_wait_ms"] = queue_wait_ms
    return result


async def _query_limiter(database_key: str, db_port: int, max_concurrent: int) -> asyncio.Semaphore:
    limiter_key = (database_key, db_port, max_concurrent)
    async with _QUERY_STATE_LOCK:
        limiter = _QUERY_LIMITERS.get(limiter_key)
        if limiter is None:
            limiter = asyncio.Semaphore(max_concurrent)
            _QUERY_LIMITERS[limiter_key] = limiter
        return limiter


async def _run_psql_with_retries(
    *,
    cfg: Any,
    db_name: str,
    db_port: int,
    sql: str,
    offset: int = 0,
    limit: int | None = None,
    count_timeout: float = 0,
    describe: bool = False,
    explain: bool = False,
    database_key: str | None = None,
    format: str = "csv",
    deadline: float | None = None,
) -> PsqlResult:
    use_pool = getattr(cfg.postgres, "driver", "psql") == "pool"
    attempts = max(0, int(getattr(cfg.postgres, "teleport_retry_attempts", 1) or 0)) + 1
    delay_attr = "pool_retry_delay_seconds" if use_pool else "teleport_retry_delay_seconds"
    retry_delay = max(0.0, float(getattr(cfg.postgres, delay_attr, 0.25) or 0.0))
    last_error: TeleportAuthExpired | None = None
    first_started = time.perf_counter()
    query_kwargs: dict[str, Any] = {
        "host": cfg.postgres.host,
        "port": db_port,
        "user": cfg.postgres.user,
        "password": cfg.postgres.password,
        "database": db_name,
        "sql": sql,
        "timeout": cfg.postgres.query_timeout_seconds,
        "max_rows": cfg.postgres.max_rows,
        "offset": offset,
        "limit": limit,
        "count_timeout": count_timeout,
        "describe": describe,
        "format": format,
        "defer_csv": format == "csv",
    }
    if explain:
        query_kwargs["explain"] = True
    if use_pool:
        query_kwargs["settings"] = pool_settings_from_config(cfg)
        query_kwargs["deadline"] = deadline
    for attempt in range(attempts):
        attempt_started = time.perf_counter()
        try:
            if use_pool:
                result = await run_pool_query(**query_kwargs)
            else:
                result = await run_psql(**query_kwargs)
            if attempt > 0 and isinstance(result.timing_ms, dict):
                # Time burnt by failed attempts + retry delay before this success.
                result.timing_ms["teleport_retry_ms"] = round(max(
                    0.0, (attempt_started - first_started) * 1000,
                ), 1)
                result.timing_ms["attempts"] = attempt + 1
            return result
        except TeleportAuthExpired as e:
            last_error = e
            # The pool already retried this statement on a fresh connection.
            if attempt >= attempts - 1 or getattr(e, "retryable", True) is False:
                raise
            if database_key is not None and tunnel_spec(cfg, database_key) is not None:
                port, error = await _prepare_database(cfg, database_key, deadline)
                if error is not None:
                    code, detail = error
                    if code == "QUERY_TIMEOUT":
                        raise TimeoutError(detail) from e
                    if code == "TELEPORT_EXPIRED":
                        raise TeleportAuthExpired(detail) from e
                    raise RuntimeError(detail) from e
                query_kwargs["port"] = port
            if retry_delay:
                await asyncio.sleep(retry_delay)
    assert last_error is not None
    raise last_error


def _db_name(cfg: Any, database_key: str) -> str:
    return getattr(cfg.postgres, _DB_KEY_TO_ATTR[database_key])


def _metadata_kwargs(cfg: Any, *, db_name: str, db_port: int) -> dict[str, Any]:
    use_pool = getattr(cfg.postgres, "driver", "psql") == "pool"
    kwargs: dict[str, Any] = {
        "host": cfg.postgres.host,
        "port": db_port,
        "user": cfg.postgres.user,
        "password": cfg.postgres.password,
        "database": db_name,
        "use_pool": use_pool,
    }
    if use_pool:
        kwargs["settings"] = pool_settings_from_config(cfg)
    return kwargs


def _index_cache_key(
    cfg: Any, *, database_key: str, db_name: str, db_port: int,
) -> tuple[Any, ...]:
    return (database_key, cfg.postgres.host, db_port, cfg.postgres.user, db_name)


async def _cached_indexes(
    cfg: Any, *, database_key: str, db_name: str, db_port: int,
) -> list[list[Any]] | None:
    """All user indexes of one database; cached in-process for an hour."""
    cache_key = _index_cache_key(cfg, database_key=database_key, db_name=db_name, db_port=db_port)
    now = time.monotonic()
    cached = _INDEX_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _INDEX_CACHE_TTL_SECONDS:
        return cached[1]
    lock = _INDEX_CACHE_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _INDEX_CACHE_TTL_SECONDS:
            return cached[1]
        failed_at = _INDEX_CACHE_FAILED_AT.get(cache_key)
        if failed_at is not None and now - failed_at < _INDEX_CACHE_FAILURE_BACKOFF_SECONDS:
            return cached[1] if cached is not None else None
        try:
            rows = await run_metadata_query(
                **_metadata_kwargs(cfg, db_name=db_name, db_port=db_port),
                sql=schema_info.ALL_INDEXES_SQL,
                params=None,
                timeout=_INDEX_HINT_STATEMENT_TIMEOUT_SECONDS,
            )
        except Exception:
            _INDEX_CACHE_FAILED_AT[cache_key] = time.monotonic()
            raise
        _INDEX_CACHE[cache_key] = (time.monotonic(), rows)
        _INDEX_CACHE_FAILED_AT.pop(cache_key, None)
        return rows


def _format_index_hint(tables: list[tuple[str, list[str]]]) -> str:
    lines = [
        "",
        "查询涉及表的现有索引（超时多因 WHERE/JOIN/ORDER BY 未命中索引；"
        "可传 explain=true 查看执行计划，或用 db_gateway_schema 查看列与索引）：",
    ]
    for label, defs in tables:
        if defs:
            lines.append(f"- {label}:")
            lines.extend(f"    {d}" for d in defs)
        else:
            lines.append(f"- {label}: 未找到索引（表不存在、无索引或名称是别名/CTE）")
    text = "\n".join(lines)
    if len(text) > _INDEX_HINT_MAX_CHARS:
        text = text[: _INDEX_HINT_MAX_CHARS - 20].rstrip() + "\n...（已截断）"
    return text


async def _timeout_index_hint(
    *, cfg: Any, database_key: str, db_name: str, db_port: int, body: str,
    deadline: float | None = None,
) -> str:
    """Index list of the tables a timed-out query reads, or "" on any failure.

    Never raises (except cancellation): the original timeout error must stay
    intact whatever happens here.
    """
    try:
        refs = referenced_tables(tokenize(body))
    except SqlLexError:
        return ""
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("timeout_index_hint_parse_failed", error=str(e)[:200])
        return ""
    if not refs:
        return ""
    budget = _INDEX_HINT_TOTAL_BUDGET_SECONDS
    if deadline is not None:
        budget = min(budget, deadline - time.monotonic())
        if deadline - time.monotonic() < 2:
            key = _index_cache_key(cfg, database_key=database_key, db_name=db_name, db_port=db_port)
            cached = _INDEX_CACHE.get(key)
            return _format_index_hint(schema_info.indexes_for_tables(refs, cached[1])) if cached else ""
    try:
        rows = await asyncio.wait_for(
            _cached_indexes(cfg, database_key=database_key, db_name=db_name, db_port=db_port),
            timeout=budget,
        )
    except asyncio.TimeoutError:
        # The budget ran out: wait_for cancelled the lookup with CancelledError,
        # which _cached_indexes does not record, so start the backoff here.
        # Cancellation of the request itself is not caught and still propagates.
        key = _index_cache_key(cfg, database_key=database_key, db_name=db_name, db_port=db_port)
        _INDEX_CACHE_FAILED_AT[key] = time.monotonic()
        logger.warning(
            "timeout_index_hint_failed",
            database=database_key,
            error=f"TimeoutError: index lookup exceeded {_INDEX_HINT_TOTAL_BUDGET_SECONDS}s",
        )
        return ""
    except Exception as e:
        logger.warning(
            "timeout_index_hint_failed",
            database=database_key,
            error=f"{type(e).__name__}: {str(e)[:200]}",
        )
        return ""
    if rows is None:
        return ""
    try:
        return _format_index_hint(schema_info.indexes_for_tables(refs, rows))
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("timeout_index_hint_format_failed", error=str(e)[:200])
        return ""


async def execute_schema_lookup(
    *,
    cfg: Any,
    database: str,
    tables: Any = None,
    table_pattern: Any = None,
) -> dict[str, Any]:
    """Columns (information_schema.columns) and indexes (pg_indexes) per table.

    Read-only catalog queries with the table names as bind parameters.
    """
    started = time.perf_counter()
    deadline = time.monotonic() + _request_budget(cfg)

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    async def fail(code: str, error: str, *, audit: bool = True) -> dict[str, Any]:
        logger.warning("db_gateway_schema_failed", database=database, code=code)
        if audit and database in _DB_KEY_TO_ATTR:
            await audit_log(
                log_path=_audit_path(cfg), deadline=deadline, database=database, sql="", status=code,
                error=error, tool="db_gateway_schema", tables=requested,
            )
        return {
            "success": False,
            "database": database,
            "code": code,
            "error": error,
            "elapsed_ms": elapsed(),
        }

    requested: list[str] = []
    if database not in _DB_KEY_TO_ATTR:
        return await fail(
            "UNKNOWN_DATABASE",
            f"unknown database key: {database}. Must be one of {list(_DB_KEY_TO_ATTR)}",
            audit=False,
        )
    disabled = _database_disabled(cfg, database)
    if disabled:
        return await fail("UNKNOWN_DATABASE", disabled, audit=False)
    pattern_mode = table_pattern is not None
    if pattern_mode:
        if tables is not None or not isinstance(table_pattern, str) or not 1 <= len(table_pattern) <= 256:
            return await fail("INVALID_ARGUMENT", "请只提供 tables 或 table_pattern；table_pattern 需为 1–256 字符",
                              audit=False)
        refs = []
    else:
        try:
            refs = schema_info.parse_table_refs(tables)
        except ValueError as e:
            return await fail("INVALID_ARGUMENT", str(e), audit=False)
    requested = [f"{r.schema}.{r.table}" if r.schema else r.table for r in refs]
    db_name = _db_name(cfg, database)
    spec = tunnel_spec(cfg, database)
    configured_port = spec.port if spec else int(getattr(cfg.postgres, _DB_KEY_TO_PORT_ATTR[database], cfg.postgres.port))
    cache_key = (database, cfg.postgres.host, configured_port, cfg.postgres.user, db_name)
    names = schema_info.lookup_names(refs)
    fresh_names: list[str] = []
    column_rows: list[list[Any]] = []
    index_rows: list[list[Any]] = []
    now = time.monotonic()
    for name in names:
        key = (*cache_key, name)
        cached = _SCHEMA_CACHE.get(key)
        if cached is None or cached[0] <= now:
            fresh_names.append(name)
        else:
            _SCHEMA_CACHE.move_to_end(key)
            column_rows.extend(cached[1])
            index_rows.extend(cached[2])

    timeout = min(
        float(_cfg_number(cfg.postgres, "query_timeout_seconds", _SCHEMA_STATEMENT_TIMEOUT_SECONDS)),
        _SCHEMA_STATEMENT_TIMEOUT_SECONDS,
    )
    if pattern_mode or fresh_names:
        if pattern_mode:
            queries = [(schema_info.PATTERN_COLUMNS_SQL, (table_pattern,)),
                       (schema_info.PATTERN_INDEXES_SQL, (table_pattern,))]
        else:
            queries = [(schema_info.COLUMNS_SQL, (fresh_names,)), (schema_info.INDEXES_SQL, (fresh_names,))]
        max_concurrent = max(1, int(getattr(cfg.postgres, "max_concurrent_queries", 3) or 3))
        attempts = max(0, int(getattr(cfg.postgres, "teleport_retry_attempts", 1) or 0)) + 1
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                for attempt in range(attempts):
                    db_port, prepare_error = await _prepare_database(cfg, database, deadline)
                    if prepare_error:
                        return await fail(*prepare_error)
                    kwargs = _metadata_kwargs(cfg, db_name=db_name, db_port=db_port)
                    limiter = await _query_limiter(database, db_port, max_concurrent)
                    try:
                        async with limiter:
                            new_columns, new_indexes = await run_metadata_queries(
                                **kwargs, queries=queries, timeout=timeout,
                            )
                        break
                    except TeleportAuthExpired:
                        if attempt >= attempts - 1:
                            raise
                        delay_attr = "pool_retry_delay_seconds" if kwargs["use_pool"] else "teleport_retry_delay_seconds"
                        await asyncio.sleep(max(0.0, _cfg_number(cfg.postgres, delay_attr, 0.25)))
        except TeleportAuthExpired as e:
            return await fail("TELEPORT_EXPIRED", str(e))
        except asyncio.TimeoutError:
            return await fail("QUERY_TIMEOUT", f"查询表结构超时（单条目录语句上限 {timeout:g}s）")
        except Exception as e:
            return await fail("QUERY_ERROR", str(e))

        expires = time.monotonic() + _SCHEMA_CACHE_TTL_SECONDS
        for name in fresh_names:
            key = (*cache_key, name)
            _SCHEMA_CACHE[key] = (
                expires, [r for r in new_columns if r[1] == name], [r for r in new_indexes if r[1] == name],
            )
            _SCHEMA_CACHE.move_to_end(key)
        while len(_SCHEMA_CACHE) > _SCHEMA_CACHE_MAX_ENTRIES:
            _SCHEMA_CACHE.popitem(last=False)
        column_rows.extend(new_columns)
        index_rows.extend(new_indexes)

    warnings: list[str] = []
    if pattern_mode:
        matches = sorted({(row[1], row[0]) for row in column_rows + index_rows})
        if len(matches) > schema_info.MAX_SCHEMA_TABLES:
            warnings.append(f"匹配超过 {schema_info.MAX_SCHEMA_TABLES} 张表；可缩小 table_pattern 获取其余表")
        refs = [schema_info.TableRef(schema, table, True, True)
                for table, schema in matches[:schema_info.MAX_SCHEMA_TABLES]]
    found, missing = schema_info.build_schema_tables(refs, column_rows, index_rows)
    if missing:
        warnings.append(
            f"未找到这些表（或当前账号无权限查看）：{', '.join(missing)}。"
            "表名区分大小写需加双引号；可写 schema.table"
        )
    await audit_log(
        log_path=_audit_path(cfg), deadline=deadline, database=database, sql="", status="OK",
        row_count=len(found), elapsed_ms=elapsed(), tool="db_gateway_schema",
        tables=requested, table_pattern=table_pattern,
    )
    logger.info("db_gateway_schema", database=database, tables=requested, found=len(found))
    return {
        "success": True,
        "database": database,
        "tables": found,
        "not_found": missing,
        "warnings": warnings,
        "elapsed_ms": elapsed(),
        "code": "",
        "error": None,
    }

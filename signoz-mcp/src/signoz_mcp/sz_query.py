"""Shared argument parsing and query construction for MCP and the sz CLI."""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial


DEFAULT_URL = "https://signoz.example.com"
LOGS_TABLE = "signoz_logs.distributed_logs_v2"


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


@dataclass(frozen=True)
class Query:
    sql: str
    start_ms: int
    end_ms: int
    panel_type: str
    window_label: str


def time_window(hours: float):
    """Return (start_ns, end_ns, start_ms, end_ms) for last N hours."""
    end_s = int(time.time())
    start_s = end_s - int(hours * 3600)
    return (start_s * 1_000_000_000, end_s * 1_000_000_000,
            start_s * 1000, end_s * 1000)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_iso_utc(value: str, name: str) -> datetime:
    """ISO 8601 -> aware UTC datetime. Values without an offset are UTC."""
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"--{name} must be ISO 8601, e.g. 2026-10-01T08:00:00Z or 2026-10-01T16:00:00+08:00")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if parsed < _EPOCH:
        raise ValueError(f"--{name} must not be before 1970-01-01")
    return parsed


def dt_to_ns(value: datetime) -> int:
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


def resolve_window(args, max_window_days: float):
    """Return (start_ns, end_ns, start_ms, end_ms, label).

    Without --start/--end this is exactly time_window(args.hours). --start/--end
    select an absolute window; a missing --end means now and a missing --start
    means --end minus --hours.
    """
    start_raw = getattr(args, "start", None)
    end_raw = getattr(args, "end", None)
    if not start_raw and not end_raw:
        start_ns, end_ns, start_ms, end_ms = time_window(args.hours)
        return start_ns, end_ns, start_ms, end_ms, f"{args.hours}h window"
    end = parse_iso_utc(end_raw, "end") if end_raw else datetime.fromtimestamp(time.time(), tz=timezone.utc)
    start = parse_iso_utc(start_raw, "start") if start_raw else end - timedelta(hours=args.hours)
    if start >= end:
        raise ValueError(f"--start ({start.isoformat()}) must be earlier than --end ({end.isoformat()})")
    days = max(1.0, max_window_days)
    if end - start > timedelta(days=days):
        raise ValueError(f"absolute window exceeds {days:g} days; split it into smaller --start/--end windows")
    start_ns, end_ns = dt_to_ns(start), dt_to_ns(end)
    start_ms = start_ns // 1_000_000
    end_ms = -(-end_ns // 1_000_000)
    label = f"{fmt_ts_ns(start_ns)} .. {fmt_ts_ns(end_ns)} UTC"
    return start_ns, end_ns, start_ms, end_ms, label


def fmt_ts_ns(ns: int) -> str:
    if not ns:
        return "?"
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def esc(s: str) -> str:
    """Escape a string for safe embedding in ClickHouse SQL single-quoted literal."""
    return s.replace("\\", "\\\\").replace("'", "\\'")


def _log_time_filters(start_ns: int, end_ns: int) -> list[str]:
    return [
        f"timestamp >= {start_ns}",
        f"timestamp <= {end_ns}",
        f"ts_bucket_start >= {start_ns // 10**9 - 1800}",
        f"ts_bucket_start <= {end_ns // 10**9}",
    ]


def _errors_sql(args, start_ns: int, end_ns: int) -> str:
    where = _log_time_filters(start_ns, end_ns)
    where.append("severity_text IN ('ERROR','FATAL')")
    if args.env:
        where.append(f"resources_string['deployment.environment'] = '{esc(args.env)}'")
    if args.deployment:
        where.append(f"resources_string['k8s.deployment.name'] = '{esc(args.deployment)}'")
    if args.tenant:
        # tenant_id is set as a structured log attribute by Dify backend,
        # not embedded in the body. attributes_string is exact-match (Map column).
        where.append(f"attributes_string['tenant_id'] = '{esc(args.tenant)}'")
    if args.grep:
        where.append(f"body LIKE '%{esc(args.grep)}%'")

    sql = (
        "SELECT id, "
        "toString(toDateTime(intDiv(timestamp,1000000000))) AS ts, "
        "severity_text AS sev, "
        "resources_string['k8s.deployment.name'] AS dep, "
        "attributes_string['tenant_id'] AS tenant, "
        "substring(body, 1, 300) AS body "
        f"FROM {LOGS_TABLE} "
        f"WHERE {' AND '.join(where)} "
        f"ORDER BY timestamp DESC LIMIT {args.limit}"
    )
    return sql


def _traceback_sql(args, start_ns: int, end_ns: int) -> str:
    where = _log_time_filters(start_ns, end_ns)
    where.append("severity_text = 'ERROR'")
    if args.id:
        where.append(f"id = '{esc(args.id)}'")
    else:
        if args.env:
            where.append(f"resources_string['deployment.environment'] = '{esc(args.env)}'")
        if args.tenant:
            where.append(f"attributes_string['tenant_id'] = '{esc(args.tenant)}'")
        if args.grep:
            where.append(f"body LIKE '%{esc(args.grep)}%'")

    sql = (
        "SELECT id, "
        "toString(toDateTime(intDiv(timestamp,1000000000))) AS ts, "
        "body, "
        "attributes_string['exception.stacktrace'] AS stacktrace, "
        "attributes_string['exception.type'] AS etype, "
        "attributes_string['exception.message'] AS emsg, "
        "attributes_string['tenant_id'] AS tenant_id "
        f"FROM {LOGS_TABLE} "
        f"WHERE {' AND '.join(where)} "
        f"ORDER BY timestamp DESC LIMIT {args.limit}"
    )
    return sql


def _query_sql(args, start_ns: int, end_ns: int) -> str:
    sql = args.sql
    # Allow user to template {start_ns} / {end_ns} into their SQL
    sql = sql.replace("{start_ns}", str(start_ns)).replace("{end_ns}", str(end_ns))
    return sql


def _schema_sql(args, start_ns: int, end_ns: int) -> str:
    table = args.table
    if "." not in table:
        table = f"signoz_logs.{table}"
    sql = f"DESCRIBE TABLE {table}"
    return sql


def _services_sql(args, start_ns: int, end_ns: int) -> str:
    where = _log_time_filters(start_ns, end_ns)
    if args.env:
        where.append(f"resources_string['deployment.environment'] = '{esc(args.env)}'")
    return services_sql(where, args.limit)


def services_sql(where: list[str], limit: int) -> str:
    return (
        "SELECT resources_string['k8s.deployment.name'] AS deployment, "
        "resources_string['service.name'] AS service, "
        "resources_string['deployment.environment'] AS environment, "
        "count(*) AS log_count "
        f"FROM {LOGS_TABLE} "
        f"WHERE {' AND '.join(where)} "
        "GROUP BY deployment, service, environment "
        "ORDER BY log_count DESC "
        f"LIMIT {limit}"
    )


def add_absolute_time(parser):
    parser.add_argument("--start", help="absolute window start, ISO 8601 (no offset = UTC)")
    parser.add_argument("--end", help="absolute window end, ISO 8601 (default: now)")


@lru_cache(maxsize=2)
def build_parser(*, cli_help: bool = True) -> argparse.ArgumentParser:
    parser_type = partial(ArgumentParser, add_help=cli_help)
    p = parser_type(
        prog="sz",
        description="Query the SigNoz v4 query_range API.",
    )
    # 公共 flag 父 parser：--json / -q 挂到每个子命令（放在子命令之后传），
    # 避免顶层-only 导致 `sz query "..." --json` 报 unrecognized arguments。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="emit raw JSON")
    common.add_argument("-q", "--quiet", action="store_true", help="suppress meta lines")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=parser_type)

    # errors
    pe = sub.add_parser("errors", parents=[common], help="search ERROR/FATAL logs")
    pe.add_argument("--tenant", help="exact match on attributes_string['tenant_id']")
    pe.add_argument("--grep", help="generic body substring filter")
    pe.add_argument("--env", help="deployment.environment filter (e.g. production, staging). Omit = no filter.")
    pe.add_argument("--deployment", help="k8s.deployment.name (e.g. dify-api-oltp)")
    pe.add_argument("--hours", type=float, default=1.0, help="lookback hours (default: 1)")
    add_absolute_time(pe)
    pe.add_argument("--limit", type=int, default=30, help="row limit (default: 30)")

    # traceback
    pt = sub.add_parser("traceback", parents=[common], help="pull exception.stacktrace from logs")
    pt.add_argument("--id", help="exact log id (most precise)")
    pt.add_argument("--tenant", help="exact match on attributes_string['tenant_id']")
    pt.add_argument("--grep", help="generic body substring filter")
    pt.add_argument("--env", help="deployment.environment filter (omit = no filter)")
    pt.add_argument("--hours", type=float, default=24.0, help="lookback hours (default: 24)")
    add_absolute_time(pt)
    pt.add_argument("--limit", type=int, default=5, help="row limit (default: 5)")

    # query
    pq = sub.add_parser("query", parents=[common], help="run a raw ClickHouse SQL")
    pq.add_argument("sql", help="ClickHouse SQL. Use {start_ns}/{end_ns} placeholders if you want auto window.")
    pq.add_argument("--hours", type=float, default=1.0, help="lookback hours window (for {start_ns}/{end_ns})")
    add_absolute_time(pq)
    pq.add_argument("--panel", default="list", choices=["list", "table", "graph"], help="panel type")

    # schema
    ps = sub.add_parser("schema", parents=[common], help="describe a SigNoz ClickHouse table")
    ps.add_argument("table", nargs="?", default="distributed_logs_v2",
                    help="table name (will prefix signoz_logs. if missing); default: distributed_logs_v2")

    # services
    psv = sub.add_parser("services", parents=[common], help="list active services / deployments")
    psv.add_argument("--env", help="deployment.environment filter")
    psv.add_argument("--hours", type=float, default=1.0, help="lookback hours (default: 1)")
    add_absolute_time(psv)
    psv.add_argument("--limit", type=int, default=30, help="row limit (default: 30)")

    return p


_SQL_BUILDERS = {
    "errors": _errors_sql,
    "traceback": _traceback_sql,
    "query": _query_sql,
    "schema": _schema_sql,
    "services": _services_sql,
}


def build_query(args: argparse.Namespace, max_window_days: float) -> Query:
    if args.cmd == "schema":
        start_ns, end_ns, start_ms, end_ms = time_window(0.05)
        label = "schema"
    else:
        args.hours = max(0.01, min(args.hours, 168.0))
        start_ns, end_ns, start_ms, end_ms, label = resolve_window(args, max_window_days)
    if hasattr(args, "limit"):
        args.limit = max(1, min(args.limit, 1000))
    return Query(
        _SQL_BUILDERS[args.cmd](args, start_ns, end_ns),
        start_ms,
        end_ms,
        getattr(args, "panel", "list"),
        label,
    )

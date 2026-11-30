"""Human-readable and JSON output for the standalone sz entry point."""

from __future__ import annotations

import asyncio
import json
import os
import sys

from .sz_query import DEFAULT_URL, build_parser, build_query
from .sz_runner import create_http_client, query_sig_noz, validate_sql


_COLUMNS = {
    "errors": ["ts", "sev", "dep", "id", "body"],
    "schema": ["name", "type", "default_type", "default_expression"],
    "services": ["environment", "service", "deployment", "log_count"],
}


def info(msg: str, args) -> None:
    if not args.quiet:
        print(msg, file=sys.stderr)


def emit(rows_list, args, columns=None):
    """Print rows in either JSON or aligned text."""
    if getattr(args, "json", False):
        # rows_list is a list of dicts (data field unwrapped)
        json.dump(rows_list, sys.stdout, ensure_ascii=False, indent=2, default=str)
        sys.stdout.write("\n")
        return
    if not rows_list:
        info("(no rows)", args)
        return
    cols = columns or list(rows_list[0].keys())
    # compute widths
    widths = {c: max(len(str(c)), max((len(str(r.get(c, "")).splitlines()[0] if r.get(c) else "")) for r in rows_list)) for c in cols}
    for c in cols:
        widths[c] = min(widths[c], 80)
    # header
    print("  ".join(str(c).ljust(widths[c]) for c in cols))
    print("  ".join("-" * widths[c] for c in cols))
    for r in rows_list:
        line_parts = []
        for c in cols:
            v = r.get(c, "")
            if v is None:
                v = ""
            s = str(v)
            # collapse newlines so the table stays one-line-per-row
            s = s.splitlines()[0] if "\n" in s else s
            if len(s) > widths[c]:
                s = s[: widths[c] - 1] + "…"
            line_parts.append(s.ljust(widths[c]))
        print("  ".join(line_parts))


def emit_tracebacks(out, args) -> None:
    if not out:
        info("(no rows)", args)
        return

    for r in out:
        print("=" * 80)
        print(f"id:        {r.get('id')}")
        print(f"ts:        {r.get('ts')} UTC")
        print(f"tenant_id: {r.get('tenant_id') or '-'}")
        print(f"body:      {r.get('body')}")
        if r.get("etype") or r.get("emsg"):
            print(f"exc.type:  {r.get('etype') or '-'}")
            print(f"exc.msg:   {r.get('emsg') or '-'}")
        print("-" * 80)
        print(r.get("stacktrace") or "(no stacktrace attribute)")


async def _request(query):
    async with create_http_client() as client:
        return await query_sig_noz(
            query,
            client=client,
            url=os.environ.get("SIGNOZ_URL", DEFAULT_URL),
            api_key=os.environ.get("SIGNOZ_API_KEY", "").strip(),
            timeout=60,
        )


def main(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["help"]:
        argv = [*argv[1:], "--help"]
    if argv[:1] == ["query"] and len(argv) > 1 and argv[1].startswith("--") and "\n" in argv[1]:
        argv = [argv[0], *argv[2:], "--", argv[1]]
    try:
        args = build_parser().parse_args(argv)
        try:
            max_days = float(os.environ.get("SZ_MAX_WINDOW_DAYS", "31"))
        except ValueError:
            max_days = 31.0
        query = build_query(args, max_days)
        validate_sql(query.sql)
        if args.cmd in {"errors", "query", "traceback"}:
            info(f"[sz] {args.cmd} | {query.window_label}", args)
        payload = asyncio.run(_request(query))
        if not payload["success"]:
            raise ValueError(payload["error"])
    except ValueError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(2) from None

    if args.cmd == "traceback" and not args.json:
        emit_tracebacks(payload["data"], args)
    else:
        emit(payload["data"], args, _COLUMNS.get(args.cmd))

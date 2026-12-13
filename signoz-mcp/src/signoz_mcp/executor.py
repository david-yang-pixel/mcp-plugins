"""Run structured-tool plans: single query, or chunked sub-window queries with merge."""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Protocol

from .deadline import Deadline, retry_once
from .log_compact import limit_log_payload
from .settings import Settings
from .structured_tools import ChunkSpec, StructuredPlan
from .timewindow import (
    TimeWindow, format_hours, format_utc, is_historical_day, split_window, utc_now, windows_payload,
)


Runner = Callable[[Any, Settings], Awaitable[dict[str, Any]]]


class ChunkRunner(Protocol):
    async def __call__(
        self, args: list[str], settings: Settings, *, remaining: float, historical: bool,
    ) -> dict[str, Any]: ...

_HIDDEN_COLUMNS = ("__sum", "__count", "__ts")


def _number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        text = str(value).strip()
        if text.lstrip("-").isdigit():
            return int(text)
        return float(text)
    except (TypeError, ValueError):
        return None


def merge_chunk_rows(chunk_rows: list[list[dict[str, Any]]], spec: ChunkSpec) -> list[dict[str, Any]]:
    """Merge per-sub-window rows by key columns, then finalize, sort, and limit."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for rows in chunk_rows:
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = tuple(str(row.get(column)) for column in spec.key_columns)
            current = merged.get(key)
            if current is None:
                merged[key] = dict(row)
                continue
            if spec.finalize == "latest":
                if (_number(row.get("__ts")) or 0) > (_number(current.get("__ts")) or 0):
                    merged[key] = dict(row)
                continue
            for column, op in spec.merge_ops.items():
                left, right = _number(current.get(column)), _number(row.get(column))
                if left is None or right is None:
                    current[column] = right if left is None else left
                elif op == "sum":
                    current[column] = left + right
                elif op == "min":
                    current[column] = min(left, right)
                else:
                    current[column] = max(left, right)

    results: list[dict[str, Any]] = []
    for row in merged.values():
        if spec.finalize == "avg":
            total, count = _number(row.get("__sum")), _number(row.get("__count"))
            row["value"] = (total / count) if total is not None and count else None
        else:
            for column in spec.merge_ops:
                number = _number(row.get(column))
                if number is not None:
                    row[column] = number
        for column in _HIDDEN_COLUMNS:
            row.pop(column, None)
        results.append(row)

    if spec.sort_column == "bucket":
        results.sort(key=lambda r: str(r.get("bucket")), reverse=spec.sort_desc)
    elif spec.sort_desc:
        results.sort(
            key=lambda r: (_number(r.get(spec.sort_column)) is None, -(_number(r.get(spec.sort_column)) or 0))
        )
    else:
        results.sort(key=lambda r: str(r.get(spec.sort_column)))
    return results[: spec.limit]


def _hours_between(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds() / 3600


def _contiguous(pieces: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    ranges: list[tuple[datetime, datetime]] = []
    for start, end in sorted(pieces):
        if ranges and ranges[-1][1] >= start:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return ranges


def _split_ranges(
    ranges: list[tuple[datetime, datetime]], max_hours: float
) -> list[tuple[datetime, datetime]]:
    pieces: list[tuple[datetime, datetime]] = []
    step = timedelta(hours=max_hours)
    for start, end in ranges:
        cursor = start
        while cursor < end:
            nxt = min(end, cursor + step)
            pieces.append((cursor, nxt))
            cursor = nxt
    return pieces


def _round_down_hours(hours: float) -> float:
    if hours >= 24:
        return float(math.floor(hours / 24) * 24)
    if hours >= 1:
        return float(math.floor(hours))
    return max(0.25, math.floor(hours * 4) / 4)


def single_query_suggestion(
    window: TimeWindow, settings: Settings, limit_seconds: float | None = None,
) -> dict[str, Any]:
    if limit_seconds is None:
        limit_seconds = settings.timeout_seconds
    resolved = window.materialize()
    assert resolved.start is not None and resolved.end is not None
    max_hours = _round_down_hours(max(0.25, window.hours / 2))
    pieces = _split_ranges([(resolved.start, resolved.end)], max_hours)
    return {
        "message": (
            f"The {format_hours(round(window.hours, 2))}h window did not finish within the "
            f"{format_hours(limit_seconds)}s query timeout. Narrow the window to at most "
            f"{format_hours(max_hours)}h (e.g. the start/end pairs in windows, newest last) "
            "or add filters such as deployment, severity, or tenant."
        ),
        "maxHours": max_hours,
        **windows_payload(pieces),
    }


def _chunk_suggestion(
    *,
    settings: Settings,
    budget_seconds: float,
    spec_hours: float,
    completed: list[tuple[datetime, datetime]],
    remaining: list[tuple[datetime, datetime]],
    elapsed: float,
    chunk_timed_out: bool,
) -> dict[str, Any]:
    if chunk_timed_out:
        max_hours = _round_down_hours(max(0.25, spec_hours / 2))
        reason = (
            f"a single {format_hours(spec_hours)}h sub-window exceeded the "
            f"{format_hours(settings.timeout_seconds)}s per-query timeout"
        )
    else:
        done_hours = sum(_hours_between(s, e) for s, e in completed)
        if done_hours and elapsed > 0:
            capacity = done_hours / elapsed * budget_seconds * 0.8
            max_hours = _round_down_hours(max(spec_hours, capacity))
        else:
            max_hours = _round_down_hours(spec_hours)
        reason = (
            f"the whole window did not finish within the "
            f"{format_hours(budget_seconds)}s total budget"
        )
    pieces = _split_ranges(_contiguous(remaining), max_hours)
    return {
        "message": (
            f"Partial result: {reason}. Re-run the remaining part with windows of at most "
            f"{format_hours(max_hours)}h (about {round(max_hours / 24, 1)} days), e.g. the "
            "start/end pairs in windows, or add filters such as deployment or severity."
        ),
        "maxHours": max_hours,
        **windows_payload(pieces),
    }


async def _run_piece(
    args: list[str], settings: Settings, run_chunk: ChunkRunner, *, deadline: Deadline, historical: bool,
) -> dict[str, Any]:
    async def attempt() -> dict[str, Any]:
        if deadline.expired:
            return {"success": False, "code": "SZ_TOTAL_TIMEOUT", "error": "No time left to query SigNoz"}
        return await run_chunk(args, settings, remaining=deadline.remaining, historical=historical)

    try:
        return await retry_once(attempt, deadline)
    except Exception as exc:  # Report one failed window while other queries continue.
        return {"success": False, "code": "SZ_FAILED", "error": str(exc)}


def _finish_result(plan: StructuredPlan, payload: dict[str, Any]) -> dict[str, Any]:
    section = payload.get("partial", payload)
    data = section.get("data")
    if isinstance(data, list) and plan.time_series_limit is not None:
        if len(data) >= plan.time_series_limit:
            section["truncated"] = True
        data = list(reversed(data))
    if plan.duration_divisor is not None and isinstance(data, list):
        rows = []
        for row in data:
            value = _number(row.get("value")) if isinstance(row, dict) else None
            rows.append(row if value is None else {**row, "duration_ms": value / plan.duration_divisor})
        data = rows
    section["data"] = data
    if plan.postprocess is not None:
        section["data"], section["compaction"] = plan.postprocess(data)
    if plan.response_budget is not None:
        limit_log_payload(payload, section, plan.response_budget)
    return payload


async def _execute_chunked(
    plan: StructuredPlan,
    settings: Settings,
    run_chunk: ChunkRunner,
    now: datetime,
    deadline: Deadline,
) -> dict[str, Any]:
    spec = plan.chunk
    scan = plan.scan
    window = plan.window.materialize(now)
    assert window.start is not None and window.end is not None
    chunk_hours = 24.0 if scan else max(0.25, float(settings.chunk_hours))
    pieces = list(reversed(split_window(window.start, window.end, chunk_hours)))
    results: dict[int, dict[str, Any]] = {}
    scanned_rows: list[dict[str, Any]] = []
    started = time.monotonic()

    async def run_piece(index: int, sql: str) -> dict[str, Any]:
        start, end = pieces[index]
        args = ["query", sql, "--start", format_utc(start), "--end", format_utc(end)]
        payload = await _run_piece(
            args, settings, run_chunk, deadline=deadline,
            historical=is_historical_day(start, end, now),
        )
        results[index] = payload
        return payload

    indices = iter(range(len(pieces)))

    async def worker() -> None:
        assert spec is not None
        for index in indices:
            await run_piece(index, spec.build_sql(index != 0))

    try:
        async with asyncio.timeout(deadline.remaining):
            if scan is not None:
                for index in indices:
                    left = scan.limit - len(scanned_rows)
                    payload = await run_piece(index, scan.build_sql(index != 0, left))
                    data = payload.get("data")
                    if payload.get("success") and isinstance(data, list):
                        scanned_rows.extend(data[:left])
                    if len(scanned_rows) >= scan.limit:
                        break
            else:
                async with asyncio.TaskGroup() as workers:
                    for _ in range(min(len(pieces), max(1, settings.chunk_concurrency))):
                        workers.create_task(worker())
    except TimeoutError:
        pass

    completed_idx = sorted(i for i, p in results.items() if p.get("success"))
    failed_idx = sorted(i for i, p in results.items() if not p.get("success"))
    stopped_early = scan is not None and len(scanned_rows) >= scan.limit and len(results) < len(pieces)
    remaining_idx = failed_idx if stopped_early else [i for i in range(len(pieces)) if i not in completed_idx]
    merged = scanned_rows
    approximate = False
    if spec is not None:
        rows_by_chunk = [results[i]["data"] for i in completed_idx if isinstance(results[i].get("data"), list)]
        approximate = any(len(rows) >= spec.row_limit for rows in rows_by_chunk)
        merged = merge_chunk_rows(rows_by_chunk, spec)

    chunking: dict[str, Any] = {
        "applied": True,
        "chunkHours": chunk_hours,
        "chunks": len(pieces),
        "completed": len(completed_idx),
        "approximate": approximate,
    }
    if stopped_early:
        chunking["stoppedEarly"] = True
    if approximate:
        assert spec is not None
        chunking["note"] = (
            f"at least one sub-window hit the {spec.row_limit}-row cap; merged values may be incomplete"
        )
    window_echo = plan.window.echo(now)

    if not remaining_idx:
        return _finish_result(
            plan, {"success": True, "data": merged, "window": window_echo, "chunking": chunking},
        )

    chunk_timed_out = any(results[i].get("code") == "SZ_TIMEOUT" for i in failed_idx)
    total_timed_out = (len(results) < len(pieces) and not stopped_early) or any(
        results[i].get("code") == "SZ_TOTAL_TIMEOUT" for i in failed_idx
    )
    if total_timed_out:
        code = "SZ_TOTAL_TIMEOUT"
        error = (
            f"chunked query exceeded the {format_hours(deadline.seconds)}s total budget "
            f"after {len(completed_idx)}/{len(pieces)} sub-windows"
        )
    else:
        first_failure = results[failed_idx[0]]
        code = str(first_failure.get("code") or "SZ_FAILED")
        start, end = pieces[failed_idx[0]]
        error = (
            f"sub-window {format_utc(start)}..{format_utc(end)} failed: "
            f"{first_failure.get('error') or code}"
        )
    completed_windows = _contiguous([pieces[i] for i in completed_idx])
    remaining_windows = _contiguous([pieces[i] for i in remaining_idx])
    partial = {
        "data": merged,
        **windows_payload(completed_windows, 50, field="completedWindows"),
        **windows_payload(remaining_windows, 50, field="remainingWindows"),
    }
    if "completedWindowsTruncated" in partial or "remainingWindowsTruncated" in partial:
        partial.update(windowsTruncated=True, totalWindows=len(completed_windows) + len(remaining_windows))
    payload: dict[str, Any] = {
        "success": False, "code": code, "error": error,
        "window": window_echo, "chunking": chunking, "partial": partial,
    }
    if chunk_timed_out or total_timed_out:
        payload["suggestion"] = _chunk_suggestion(
            settings=settings,
            budget_seconds=deadline.seconds,
            spec_hours=chunk_hours,
            completed=[pieces[i] for i in completed_idx],
            remaining=[pieces[i] for i in remaining_idx],
            elapsed=time.monotonic() - started,
            chunk_timed_out=chunk_timed_out and not total_timed_out,
        )
    return _finish_result(plan, payload)


async def execute_plan(
    plan: StructuredPlan,
    settings: Settings,
    *,
    run_single: Runner,
    run_chunk: ChunkRunner,
    now: datetime | None = None,
    deadline: Deadline | None = None,
) -> dict[str, Any]:
    now = now or utc_now()
    if deadline is None:
        deadline = Deadline(settings.total_timeout_seconds)
    threshold = max(0.0, float(settings.chunk_threshold_hours))
    long_window = plan.window.hours > threshold
    if (plan.chunk is not None and long_window) or plan.scan is not None:
        return await _execute_chunked(plan, settings, run_chunk, now, deadline)

    payload = dict(await run_single(plan.args, settings))
    payload["window"] = plan.window.echo(now)
    if long_window and plan.chunk_unavailable_reason:
        payload["chunking"] = {"applied": False, "reason": plan.chunk_unavailable_reason}
    if not payload.get("success") and payload.get("code") == "SZ_TIMEOUT":
        payload["suggestion"] = single_query_suggestion(
            plan.window, settings, limit_seconds=min(settings.timeout_seconds, deadline.seconds),
        )
    return _finish_result(plan, payload) if payload.get("success") else payload

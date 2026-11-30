"""Shrink log rows returned by signoz_search_logs without losing the useful parts."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any


DEDUP_MIN_CHARS = 120


def truncate_text(value: str, max_chars: int) -> tuple[str, bool]:
    if len(value) <= max_chars:
        return value, False
    head = max(1, int(max_chars * 0.6))
    tail = max(1, max_chars - head)
    omitted = len(value) - head - tail
    return f"{value[:head]}\n…[truncated {omitted} chars]…\n{value[-tail:]}", True


def _label(path: tuple[str, ...]) -> str:
    return ".".join(path) if len(path) == 1 else f"{path[0]}['{path[1]}']"


def _strip_map(
    value: dict[str, Any], denylist: frozenset[str], dropped: set[str],
) -> dict[str, Any]:
    dropped.update(denylist.intersection(value))
    return {key: item for key, item in value.items() if key not in denylist and item not in ("", None)}


def _compact_row(
    row: dict[str, Any],
    denylist: frozenset[str],
    max_chars: int,
    dropped: set[str],
    counters: dict[str, int],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, dict):
            out[key] = _strip_map(value, denylist, dropped)
        else:
            out[key] = value

    # Collect long text slots and keep only the longest copy of repeated text
    # (e.g. a traceback present both in body and attributes['exception.stacktrace']).
    slots: list[tuple[tuple[str, ...], str]] = []
    for key, value in out.items():
        if isinstance(value, str) and len(value) >= DEDUP_MIN_CHARS:
            slots.append(((key,), value))
        elif isinstance(value, dict):
            for inner_key, inner_value in value.items():
                if isinstance(inner_value, str) and len(inner_value) >= DEDUP_MIN_CHARS:
                    slots.append(((key, inner_key), inner_value))
    slots.sort(key=lambda slot: (-len(slot[1].strip()), slot[0] != ("body",)))
    kept_slots: list[tuple[tuple[str, ...], str]] = []
    for path, value in slots:
        needle = value.strip()
        owner = next((kept_path for kept_path, kept in kept_slots if needle in kept), None)
        if owner is None:
            kept_slots.append((path, value))
            continue
        marker = f"[duplicate of {_label(owner)}]"
        if len(path) == 1:
            out[path[0]] = marker
        else:
            out[path[0]][path[1]] = marker
        counters["deduplicated"] += 1

    for key, value in list(out.items()):
        if isinstance(value, str):
            out[key], cut = truncate_text(value, max_chars)
            counters["truncated"] += int(cut)
        elif isinstance(value, dict):
            for inner_key, inner_value in list(value.items()):
                if isinstance(inner_value, str):
                    value[inner_key], cut = truncate_text(inner_value, max_chars)
                    counters["truncated"] += int(cut)
    return out


def compact_log_rows(
    rows: Any,
    *,
    denylist: frozenset[str],
    max_chars: int,
) -> tuple[Any, dict[str, Any]]:
    """Drop denylisted map keys and empty values, de-duplicate repeated long text,
    and truncate long strings (head + tail kept, marked inline)."""
    if not isinstance(rows, list):
        return rows, {"compact": True}
    dropped: set[str] = set()
    counters = {"deduplicated": 0, "truncated": 0}
    compacted = [
        _compact_row(row, denylist, max_chars, dropped, counters) if isinstance(row, dict) else row
        for row in rows
    ]
    meta: dict[str, Any] = {
        "compact": True,
        "maxFieldChars": max_chars,
        "droppedKeys": sorted(dropped),
        "deduplicated": counters["deduplicated"],
        "truncated": counters["truncated"],
    }
    return compacted, meta


def limit_log_payload(payload: dict[str, Any], section: dict[str, Any], max_chars: int) -> None:
    """Keep the newest prefix of rows within the serialized tool payload budget."""
    rows = section.get("data")
    if not isinstance(rows, list):
        return
    meta = section["compaction"]
    meta["maxResponseChars"] = max_chars
    section["data"] = kept = []
    # Reserve room for the largest possible omission count.
    meta["truncatedRows"] = len(rows)
    size = len(json.dumps(payload, ensure_ascii=False))
    if size > max_chars:
        _limit_log_metadata(payload, section, max_chars)
        size = len(json.dumps(payload, ensure_ascii=False))
    for row in rows:
        size += len(json.dumps(row, ensure_ascii=False)) + (2 if kept else 0)
        if size > max_chars:
            break
        kept.append(row)
    if len(kept) < len(rows):
        meta["truncatedRows"] = len(rows) - len(kept)
    else:
        meta.pop("truncatedRows")


def _limit_log_metadata(payload: dict[str, Any], section: dict[str, Any], max_chars: int) -> None:
    meta = section["compaction"]
    if meta.pop("droppedKeys", []):
        meta["droppedKeysTruncated"] = True
    if len(json.dumps(payload, ensure_ascii=False)) <= max_chars:
        return

    if (error := payload.get("error")) and len(error) > 120:
        payload["error"] = "".join(char if char.isprintable() else " " for char in error[:120])
        payload["errorTruncated"] = True
    suggestion = payload.get("suggestion", {})
    windows = (
        (suggestion, "windows", "totalWindows"),
        (section, "completedWindows", "totalCompletedWindows"),
        (section, "remainingWindows", "totalRemainingWindows"),
    )
    for owner, field, total_field in windows:
        entries = owner.get(field, [])
        if entries and len(json.dumps(payload, ensure_ascii=False)) > max_chars:
            owner.setdefault(total_field, len(entries))
            owner[f"{field}Truncated"] = True
            owner[field] = []
    if section.get("completedWindowsTruncated") or section.get("remainingWindowsTruncated"):
        section["windowsTruncated"] = True
        section["totalWindows"] = sum(
            section.get(total_field, len(section.get(field, [])))
            for _, field, total_field in windows[1:]
        )
    if len(json.dumps(payload, ensure_ascii=False)) > max_chars:
        suggestion.pop("message", None)


def compact_trace_rows(
    rows: Any, *, denylist: frozenset[str], max_chars: int,
) -> tuple[Any, dict[str, Any]]:
    """Drop noisy span attributes and store each repeated resource map once."""
    meta: dict[str, Any] = {"compact": True}
    if not isinstance(rows, list):
        return rows, meta

    compacted = []
    resources_by_row: list[tuple[dict[str, Any], str]] = []
    dropped: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            compacted.append(row)
            continue
        span = dict(row)
        for key in ("attributes_string", "resources_string"):
            value = span.get(key)
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    continue
            if not isinstance(value, dict):
                continue
            cleaned = _strip_map(value, denylist, dropped)
            if not cleaned:
                span.pop(key)
                continue
            span[key] = {
                name: truncate_text(text, max_chars)[0] if isinstance(text, str) else text
                for name, text in cleaned.items()
            }
        if isinstance(span.get("resources_string"), dict):
            canonical = json.dumps(span["resources_string"], ensure_ascii=False, sort_keys=True)
            resources_by_row.append((span, canonical))
        compacted.append(span)

    counts = Counter(canonical for _, canonical in resources_by_row)
    shared: list[dict[str, Any]] = []
    indices: dict[str, int] = {}
    for span, canonical in resources_by_row:
        if counts[canonical] < 2:
            continue
        resource_map = span.pop("resources_string")
        if canonical not in indices:
            indices[canonical] = len(shared)
            shared.append(resource_map)
        span["resourcesRef"] = indices[canonical]
    if shared:
        meta["resourceSets"] = shared
    if dropped:
        meta["droppedKeys"] = sorted(dropped)
    return compacted, meta

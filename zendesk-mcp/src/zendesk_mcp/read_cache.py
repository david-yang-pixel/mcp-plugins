"""Small, process-local cache for Zendesk JSON reads."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple
from weakref import WeakValueDictionary

from requests.exceptions import Timeout

from .client import ZendeskApiError
from .settings import Settings
from .transport import remaining_time

_MAX_BYTES = 2 * 1024 * 1024
_MAX_ENTRY_BYTES = 256 * 1024
_SHORT_READS = {"get_ticket", "get_ticket_comments"}
_CacheKey = tuple[tuple[Settings, str, int | None], str]


class _Entry(NamedTuple):
    expires: float
    version: str | None
    body: bytes


_LOCK = threading.Lock()
_CACHE: dict[_CacheKey, _Entry] = {}
_CACHE_LOAD_LOCKS: WeakValueDictionary[_CacheKey, threading.Lock] = WeakValueDictionary()


def _invalidate_locked(
    settings: Settings, ticket_id: int | None, keep_load: _CacheKey | None = None,
) -> None:
    for mapping in (_CACHE, _CACHE_LOAD_LOCKS):
        for key in list(mapping):
            scope, _, resource = key[0]
            if scope == settings and (ticket_id is None or resource == ticket_id):
                if mapping is _CACHE_LOAD_LOCKS and key == keep_load:
                    continue
                mapping.pop(key, None)


def invalidate(settings: Settings, ticket_id: int | None = None) -> None:
    """Detach in-flight loads as well as stored results, without waiting for I/O."""
    with _LOCK:
        _invalidate_locked(settings, ticket_id)


def _check_version_locked(
    settings: Settings, ticket_id: int, stamp: str | None, keep_load: _CacheKey | None = None,
) -> None:
    if stamp and any(
        scope == settings and resource == ticket_id and entry.version and entry.version != stamp
        for ((scope, _, resource), _), entry in _CACHE.items()
    ):
        _invalidate_locked(settings, ticket_id, keep_load)


def observe_ticket(settings: Settings, ticket_id: int, ticket: dict[str, Any]) -> None:
    """Direct reads can also discover an external update."""
    with _LOCK:
        _check_version_locked(settings, ticket_id, str(ticket.get("updated_at") or ""))


def _store(key: _CacheKey, entry: _Entry, limit: int, now: float) -> None:
    # Called with _LOCK held. Recount the small, bounded set on inserts only.
    _CACHE.pop(key, None)
    for old, item in list(_CACHE.items()):
        if item.expires <= now:
            del _CACHE[old]
    size = sum(len(item.body) for item in _CACHE.values()) + len(entry.body)
    while len(_CACHE) >= limit or size > _MAX_BYTES:
        size -= len(_CACHE.pop(next(iter(_CACHE))).body)
    _CACHE[key] = entry


def cached_read(
    name: str,
    args: dict[str, Any],
    settings: Settings,
    loader: Callable[[], dict[str, Any]],
    *,
    force_refresh: bool = False,
    resource_id: int | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    ttl = settings.cache_ttl_seconds
    if name in _SHORT_READS:
        # Writes can invalidate local snapshots only in a single-worker deployment.
        if settings.workers != 1:
            return loader()
        ttl = min(ttl, settings.ticket_cache_ttl_seconds, 10.0)
    if ttl <= 0 or settings.cache_max_entries <= 0:
        return loader()

    # Credential files are atomically replaced on reauthorization and rotation.
    # Never put the contents of an OAuth file in a cache key.
    generation = None
    if settings.uses_oauth:
        try:
            stat = Path(settings.zendesk_oauth_file).stat()
        except OSError:
            return loader()
        generation = (stat.st_ino, stat.st_ctime_ns)
    query = json.dumps((generation, args), sort_keys=True)
    if len(query) > 4096 or (version and len(version) > 256):
        return loader()
    key = ((settings, name, resource_id), query)
    with _LOCK:
        load_lock = _CACHE_LOAD_LOCKS.setdefault(key, threading.Lock())
    remaining = remaining_time()
    if not load_lock.acquire(timeout=remaining if remaining is not None else -1):
        raise Timeout("Zendesk cache load deadline exceeded")
    try:
        remaining_time()
        with _LOCK:
            cached = None if force_refresh else _CACHE.get(key)
        if cached and (name == "get_ticket" or cached.version == version) and cached.expires > time.monotonic():
            return json.loads(cached.body)
        try:
            data = loader()
        except ZendeskApiError as exc:
            if resource_id is None and cached and exc.status_code not in (401, 403, 404):
                # Preserve the existing marked fallback for non-ticket metadata only.
                stale = json.loads(cached.body)
                stale["_cache"] = {"stale": True, "error": exc.message, "detail": exc.detail}
                return stale
            raise

        remaining_time()
        if name == "get_ticket":
            ticket = data.get("ticket")
            if not isinstance(ticket, dict) or ticket.get("id") != resource_id:
                return data
            version = str(ticket.get("updated_at") or "") or None
        if name == "get_ticket_comments" and not isinstance(data.get("comments"), list):
            return data
        if name == "get_ticket_conversation_log" and force_refresh and version is None:
            return data
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        with _LOCK:
            # Never refill after a write, refresh or authorization change.
            if _CACHE_LOAD_LOCKS.get(key) is not load_lock:
                return data
            if name == "get_ticket":
                _check_version_locked(settings, resource_id, version, keep_load=key)
            if len(body) <= _MAX_ENTRY_BYTES:
                now = time.monotonic()
                _store(key, _Entry(now + ttl, version, body), settings.cache_max_entries, now)
        return data
    finally:
        load_lock.release()

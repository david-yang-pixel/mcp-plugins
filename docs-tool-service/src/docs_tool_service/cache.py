from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from weakref import WeakValueDictionary

logger = logging.getLogger(__name__)
RETRY_SECONDS = 60.0


@dataclass(frozen=True)
class Loaded[T]:
    value: T
    partial: bool = False


@dataclass
class Cached[T]:
    value: T
    updated_at: float
    refresh_at: float
    expires_at: float


class RefreshCache[K, T]:
    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[K, Cached[T]] = OrderedDict()
        self._locks: WeakValueDictionary[K, asyncio.Lock] = WeakValueDictionary()
        self._tasks: dict[K, asyncio.Task[Cached[T]]] = {}

    def peek(self, key: K) -> T | None:
        """Return a candidate for reuse after revalidation, without extending its TTL."""
        entry = self._entries.get(key)
        return entry.value if entry is not None else None

    def prune_expired(self) -> None:
        """Drop hard-expired values without cancelling any shared reloads."""
        now = time.monotonic()
        for key in [key for key, entry in self._entries.items() if now >= entry.expires_at]:
            del self._entries[key]

    async def get(
        self,
        key: K,
        load: Callable[[], Awaitable[Loaded[T]]],
        *,
        ttl: float,
        stale: float = 0,
        refresh: bool = False,
    ) -> Cached[T]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            self.prune_expired()
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            now = time.monotonic()
            if not refresh and entry is not None and now < entry.refresh_at:
                return entry

            task = self._tasks.get(key)
            if task is None:
                task = asyncio.create_task(self._load(key, load, ttl, stale))
                self._tasks[key] = task
                task.add_done_callback(self._consume_exception)
            if not refresh and entry is not None and now < entry.expires_at:
                return entry

        # A disconnected caller must not cancel the load shared by other callers.
        return await asyncio.shield(task)

    async def _load(
        self, key: K, load: Callable[[], Awaitable[Loaded[T]]], ttl: float, stale: float
    ) -> Cached[T]:
        try:
            result = await load()
            if result.partial:
                ttl = min(ttl, RETRY_SECONDS)
                stale = min(stale, 4 * RETRY_SECONDS)
            now = time.monotonic()
            entry = Cached(result.value, time.time(), now + ttl, now + ttl + stale)
            self.prune_expired()
            self._entries[key] = entry
            self._entries.move_to_end(key)
            if len(self._entries) > self._capacity:
                self._entries.popitem(last=False)
            return entry
        except Exception as exc:
            entry = self._entries.get(key)
            now = time.monotonic()
            if stale and entry is not None and now < entry.expires_at:
                entry.refresh_at = min(entry.expires_at, now + RETRY_SECONDS)
                logger.warning("Official content refresh failed, keeping cached data: %s", exc)
            raise
        finally:
            self._tasks.pop(key, None)

    @staticmethod
    def _consume_exception(task: asyncio.Task[Cached[T]]) -> None:
        if not task.cancelled():
            task.exception()

    async def aclose(self) -> None:
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._entries.clear()

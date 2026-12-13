"""Execution slots, a bounded FIFO queue, deadline-aware waiting and breaker fast-fail."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from .deadline import Deadline
from .upstream import UpstreamState

logger = logging.getLogger("signoz_mcp.runtime")

BUSY_LOG_INTERVAL_SECONDS = 10.0

# Outcomes a waiter's future resolves to.
_GRANTED = "granted"
_UNAVAILABLE = "unavailable"


def _failure(code: str, error: str) -> dict[str, Any]:
    return {"success": False, "code": code, "error": error}


class QueryScheduler:
    """Runs SigNoz queries in at most `max_running` slots with a bounded FIFO wait queue.

    A released slot is handed directly to the oldest waiter, so `running` counts
    slots that are granted but whose waiter has not resumed yet.
    """

    def __init__(
        self, *, max_running: int, queue_limit: int, state: UpstreamState | None = None,
        min_start_seconds: float = 1.0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_running = max_running
        self._queue_limit = queue_limit
        self._state = state
        self._min_start_seconds = min_start_seconds
        self._clock = clock
        self._running = 0
        self._waiters: deque[asyncio.Future[str]] = deque()
        self.busy_rejections = 0
        self._busy_unlogged = 0
        self._busy_logged_at: float | None = None
        if state is not None:
            state.subscribe(self._on_breaker_change)

    @property
    def running(self) -> int:
        return self._running

    @property
    def queued(self) -> int:
        return len(self._waiters)

    async def run(
        self, job: Callable[[float], Awaitable[dict[str, Any]]], deadline: Deadline, *,
        query_timeout: float,
    ) -> dict[str, Any]:
        if self._state is not None and self._state.breaker_open:
            return self._unavailable()
        if deadline.remaining < self._min_start_seconds:
            return self._no_time_left()
        if self._running < self._max_running:
            self._running += 1
            return await self._execute(job, deadline, query_timeout)
        if len(self._waiters) >= self._queue_limit:
            return self._busy()

        outcome = await self._wait(deadline)
        if outcome is None:
            return self._no_time_left()
        if outcome == _UNAVAILABLE:
            return self._unavailable()
        if deadline.remaining < self._min_start_seconds:
            self._release()
            return self._no_time_left()
        return await self._execute(job, deadline, query_timeout)

    async def _execute(
        self, job: Callable[[float], Awaitable[dict[str, Any]]], deadline: Deadline,
        query_timeout: float,
    ) -> dict[str, Any]:
        # The caller already holds a slot; it is released however the job ends.
        try:
            return await job(deadline.timeout(query_timeout))
        finally:
            self._release()

    async def _wait(self, deadline: Deadline) -> str | None:
        """Queue until granted a slot (_GRANTED), the breaker opens (_UNAVAILABLE) or time runs out (None)."""
        waiter: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        started = self._clock()
        try:
            await asyncio.wait({waiter}, timeout=deadline.remaining)
        except asyncio.CancelledError:
            self._abandon(waiter)
            raise
        finally:
            deadline.queue_seconds += self._clock() - started
        if not waiter.done():
            self._abandon(waiter)
            return None
        return waiter.result()

    def _abandon(self, waiter: asyncio.Future[str]) -> None:
        """Leave the queue; a slot granted in the meantime goes to the next waiter."""
        if waiter.done():
            if not waiter.cancelled() and waiter.result() == _GRANTED:
                self._release()
            return
        waiter.cancel()
        try:
            self._waiters.remove(waiter)
        except ValueError:
            pass

    def _release(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(_GRANTED)
                return
        self._running -= 1

    def _on_breaker_change(self, is_open: bool) -> None:
        # Called synchronously by UpstreamState; must never raise.
        if not is_open:
            return
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(_UNAVAILABLE)

    def _unavailable(self) -> dict[str, Any]:
        assert self._state is not None
        return _failure("SZ_UNAVAILABLE", self._state.unavailable_error())

    @staticmethod
    def _no_time_left() -> dict[str, Any]:
        return _failure("SZ_TOTAL_TIMEOUT", "No time left to query SigNoz")

    def _busy(self) -> dict[str, Any]:
        self.busy_rejections += 1
        self._busy_unlogged += 1
        now = self._clock()
        if self._busy_logged_at is None or now - self._busy_logged_at >= BUSY_LOG_INTERVAL_SECONDS:
            logger.warning(
                "signoz-mcp busy: rejected %d queries since last report; %d running, %d waiting",
                self._busy_unlogged, self._running, len(self._waiters),
            )
            self._busy_logged_at = now
            self._busy_unlogged = 0
        return _failure(
            "SZ_BUSY",
            f"signoz-mcp is busy: {self._running} queries running, "
            f"{len(self._waiters)} waiting; retry shortly",
        )

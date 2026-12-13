"""Per-call time budget and the shared retry rule."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

RETRY_BACKOFF_SECONDS = 0.1


class Deadline:
    """Time budget of one tool call, plus the time its queries spent waiting for a slot."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self.queue_seconds = 0.0
        self._clock = clock
        self._end = clock() + seconds

    @property
    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    @property
    def expired(self) -> bool:
        return self.remaining <= 0

    def timeout(self, cap: float) -> float:
        return min(cap, self.remaining)


async def retry_once(
    attempt: Callable[[], Awaitable[dict[str, Any]]], deadline: Deadline,
) -> dict[str, Any]:
    """Run attempt(); retry once after a short backoff if it is retryable and time remains."""
    result = await attempt()
    if result.get("retryable") is True and deadline.remaining > RETRY_BACKOFF_SECONDS:
        await asyncio.sleep(RETRY_BACKOFF_SECONDS)
        return await attempt()
    return result

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx

logger = logging.getLogger("signoz_mcp.runtime")

Kind = Literal["ok", "rejected", "timeout", "pool_timeout", "unreachable", "gateway"]

_TIMEOUT_STATUSES = {408, 504, 524}
_TIMEOUT_ERROR_TYPES = {"timeout", "canceled"}


def _json_object(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def classify_response(response: httpx.Response) -> Kind:
    """Classify an HTTP response by who answered: SigNoz itself or a gateway in front of it."""
    body = _json_object(response)
    if body is not None and body.get("status") == "error":
        return "timeout" if body.get("errorType") in _TIMEOUT_ERROR_TYPES else "rejected"
    if response.status_code in _TIMEOUT_STATUSES:
        return "timeout"
    if response.is_success:
        return "ok" if body is not None else "rejected"
    if 400 <= response.status_code < 500:
        return "rejected"
    return "gateway"


def classify_exception(exc: BaseException) -> Kind:
    if isinstance(exc, httpx.PoolTimeout):
        return "pool_timeout"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    return "unreachable"


_ALWAYS_COUNTED: frozenset[str] = frozenset({"unreachable", "gateway", "pool_timeout"})


class UpstreamState:
    """Aggregates query and probe outcomes into a circuit breaker and a readiness signal."""

    def __init__(
        self, *, breaker_failures: int = 3, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._breaker_failures = breaker_failures
        self._clock = clock
        self._listeners: list[Callable[[bool], None]] = []
        self._consecutive = 0
        self._last_failure = ""
        self._breaker_open = False
        # (kind, code, error, recorded_at) of the latest probe
        self._probe: tuple[str, str | None, str | None, float] | None = None
        self._failing_since: float | None = None

    def subscribe(self, listener: Callable[[bool], None]) -> None:
        self._listeners.append(listener)

    @property
    def breaker_open(self) -> bool:
        return self._breaker_open

    @property
    def ready(self) -> bool:
        return self._probe is not None and self._probe[0] == "ok"

    @property
    def probe_failing(self) -> bool:
        return self._probe is not None and self._probe[0] != "ok"

    def record_query(self, kind: Kind, *, connect_timeout: bool = False) -> None:
        if kind in ("ok", "rejected"):
            self._reset()
        elif kind in _ALWAYS_COUNTED or (kind == "timeout" and connect_timeout):
            self._count_failure(kind)

    def record_probe(self, kind: Kind, *, code: str | None = None, error: str | None = None) -> None:
        now = self._clock()
        was_failing = self.probe_failing
        was_known = self._probe is not None
        self._probe = (kind, code, error, now)
        if kind == "ok":
            if was_failing and self._failing_since is not None:
                logger.warning(
                    "SigNoz probe recovered after %.0fs of failures", now - self._failing_since,
                )
            self._failing_since = None
            self._reset()
            return
        if not was_known or not was_failing:
            self._failing_since = now
            logger.warning("SigNoz probe failing: kind=%s code=%s error=%s", kind, code, error)
        if kind == "rejected":
            self._reset()
        else:
            self._count_failure(error or kind)

    def unavailable_error(self) -> str:
        return (
            f"SigNoz is unavailable (circuit open after {self._consecutive} consecutive "
            f"failures); last failure: {self._last_failure}"
        )

    def snapshot(self) -> dict[str, Any]:
        probe = None
        if self._probe is not None:
            kind, code, error, at = self._probe
            probe = {"kind": kind, "code": code, "error": error, "age_seconds": self._clock() - at}
        return {
            "signoz": "starting" if self._probe is None else ("ok" if self.ready else "failing"),
            "breaker": "open" if self._breaker_open else "closed",
            "probe": probe,
        }

    def _count_failure(self, description: str) -> None:
        self._consecutive += 1
        self._last_failure = description
        if (
            self._breaker_failures > 0
            and self._consecutive >= self._breaker_failures
            and not self._breaker_open
        ):
            self._breaker_open = True
            logger.warning(
                "SigNoz circuit breaker open after %d consecutive failures; last failure: %s",
                self._consecutive, description,
            )
            self._notify(True)

    def _reset(self) -> None:
        self._consecutive = 0
        if self._breaker_open:
            self._breaker_open = False
            logger.warning("SigNoz circuit breaker closed")
            self._notify(False)

    def _notify(self, is_open: bool) -> None:
        for listener in self._listeners:
            listener(is_open)


class Prober:
    """Runs the SigNoz probe in the background so no health endpoint waits on SigNoz.

    Probes at once, then every `interval` seconds, or every `retry_interval` seconds
    while the last probe failed or the breaker is open; the breaker opening cuts the
    current wait short. The probe records its own outcome on the state.
    """

    def __init__(
        self, probe: Callable[[], Awaitable[Any]], state: UpstreamState, *,
        interval: float, retry_interval: float,
    ) -> None:
        self._probe = probe
        self._state = state
        self._interval = interval
        self._retry_interval = retry_interval
        self._wake = asyncio.Event()
        self._stopping = False
        self.task: asyncio.Task[None] | None = None
        state.subscribe(self._on_breaker_change)

    def start(self) -> None:
        self.task = asyncio.create_task(self._loop(), name="signoz-probe")

    async def stop(self) -> None:
        self._stopping = True
        if self.task is None:
            return
        self.task.cancel()
        # Waits for the loop to finish without re-raising its cancellation here.
        await asyncio.wait({self.task})

    @property
    def stopped_unexpectedly(self) -> bool:
        return self.task is not None and self.task.done() and not self._stopping

    def _on_breaker_change(self, is_open: bool) -> None:
        if is_open:
            self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self._probe()
            except Exception:
                logger.exception("SigNoz probe raised; the probe loop keeps running")
            # A breaker that opened during this probe needs no extra probe.
            self._wake.clear()
            failing = self._state.probe_failing or self._state.breaker_open
            try:
                async with asyncio.timeout(self._retry_interval if failing else self._interval):
                    await self._wake.wait()
            except TimeoutError:
                pass

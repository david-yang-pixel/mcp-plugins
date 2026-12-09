"""Shared SigNoz HTTP client that replaces itself after repeated timeouts."""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx


logger = logging.getLogger(__name__)


class RebuildingClient:
    """Hand out the current httpx client; replace it after consecutive timeouts.

    Requests already running on a replaced client finish on it, and it is closed
    once the last of them returns, so a rebuild never aborts a working query.
    """

    def __init__(
        self, factory: Callable[[], httpx.AsyncClient], *, reset_after_failures: int = 3,
    ) -> None:
        self._factory = factory
        self._reset_after = max(1, reset_after_failures)
        self._client = factory()
        self._leases: Counter[httpx.AsyncClient] = Counter()
        self._retired: set[httpx.AsyncClient] = set()
        self._failures = 0
        self.rebuilds = 0

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[httpx.AsyncClient]:
        client = self._client
        self._leases[client] += 1
        try:
            yield client
        finally:
            self._leases[client] -= 1
            if client in self._retired and self._leases[client] <= 0:
                self._retired.discard(client)
                del self._leases[client]
                await client.aclose()

    def record(self, client: httpx.AsyncClient, *, timed_out: bool) -> None:
        """Count a pool or request timeout; any response from SigNoz resets the streak."""
        if client is not self._client:
            return  # A replaced client's outcome says nothing about the current one.
        if not timed_out:
            self._failures = 0
            return
        self._failures += 1
        if self._failures >= self._reset_after:
            self._retired.add(self._client)
            self._client = self._factory()
            self._failures = 0
            self.rebuilds += 1
            logger.warning(
                "rebuilt the SigNoz HTTP client after %d consecutive pool/request timeouts",
                self._reset_after,
            )

    async def aclose(self) -> None:
        clients = [self._client, *self._retired]
        self._retired.clear()
        for client in clients:
            await client.aclose()

    async def __aenter__(self) -> RebuildingClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

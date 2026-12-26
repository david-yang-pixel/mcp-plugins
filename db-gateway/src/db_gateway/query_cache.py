"""Explicitly reusable, complete SQL pages, scoped to one live gateway session."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import weakref
from collections import OrderedDict
from typing import Any, NamedTuple

from db_gateway.teleport_session import SESSION
from db_gateway.tsh_daemons import tunnel_daemon, tunnel_spec

MAX_AGE_MS = 60_000
_MAX_PAGES = 32
_MAX_BYTES_PER_PAGE = 64 * 1024


class _Page(NamedTuple):
    started: float
    payload: bytes
    timer: asyncio.TimerHandle


class QueryCache:
    """Owned by the gateway event loop. Never store SQL text, live cursors or credentials."""

    def __init__(self) -> None:
        self.pages: OrderedDict[bytes, _Page] = OrderedDict()
        self._owner = None
        self._session = None
        self._epoch = 0

    def clear(self) -> None:
        for page in self.pages.values():
            page.timer.cancel()
        self.pages.clear()
        self._epoch += 1
        self._owner = self._session = None

    def key(self, cfg: Any, database: str, port: int, sql: str, *options: Any) -> bytes | None:
        # Without a managed tunnel we cannot identify authorization changes.
        session = SESSION.current()
        if session is None or not session.usable() or SESSION.blocked:
            self.clear()
            return None
        if session is not self._session or not self._owner or self._owner() is not cfg:
            self.clear()
        pg = cfg.postgres
        spec = tunnel_spec(cfg, database)
        if pg.driver != "pool" or spec is None or port != spec.port:
            return None
        self._owner, self._session = weakref.ref(cfg), session
        identity = (self._epoch, session.generation, database, pg.host, port, pg.user, spec.db_name, spec.teleport_db,
                    tunnel_daemon(database).starts, sql, options)
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).digest()

    def discard(self, key: bytes) -> None:
        old = self.pages.pop(key, None)
        if old is not None:
            old.timer.cancel()

    def get(self, key: bytes, age_ms: int) -> tuple[dict[str, Any], float] | None:
        entry = self.pages.get(key)
        if entry is None:
            return None
        age = (time.monotonic() - entry.started) * 1000
        if not age_ms or age >= age_ms or entry.timer.when() <= asyncio.get_running_loop().time():
            self.discard(key)
            return None
        self.pages.move_to_end(key)
        return json.loads(entry.payload), round(age, 2)

    def put(self, key: bytes, started: float, age_ms: int, data: dict[str, Any]) -> None:
        # Concurrent independent queries may finish in reverse order.
        old = self.pages.get(key)
        if old is not None and old.started > started:
            return
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        ttl = age_ms / 1000 - (time.monotonic() - started)
        if ttl <= 0 or len(payload) > _MAX_BYTES_PER_PAGE:
            return
        self.discard(key)
        if len(self.pages) >= _MAX_PAGES:
            self.discard(next(iter(self.pages)))
        timer = asyncio.get_running_loop().call_later(ttl, self.discard, key)
        self.pages[key] = _Page(started, payload, timer)


PAGES = QueryCache()

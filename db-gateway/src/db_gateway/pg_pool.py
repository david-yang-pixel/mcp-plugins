"""Persistent PostgreSQL connections (psycopg pool) for the DB Gateway.

Every psql invocation opens a new connection through the local
``tsh proxy db --tunnel`` port, and that handshake (TLS to the Teleport proxy,
DB agent, Postgres auth) costs about two seconds per query. A pool keeps the
connections open, so a query only pays its own round trips.

db-gateway renews its own Teleport session about every 50 minutes
(``teleport_session``); established connections outlive the certificate that
opened them. Connections must still not be handed out dead, so:

* ``maintenance.py`` verifies idle connections in the background
  (``PoolManager.keepalive``), replacing dead ones before a query needs them;
  nothing is drained just because certificates changed;
* a connection failure right after checkout (dropped while idle) is retried at
  once on a fresh connection;
* other connection-level failures are ``TeleportAuthExpired`` and drain the
  affected pool, letting the existing retry loop reconnect after a short delay;
* idle connections above ``pool_min_size`` are recycled (``pool_max_idle_seconds``)
  and ones not used or verified for ``pool_check_idle_seconds`` are probed at
  checkout (a safety net while the keepalive runs).

Read-only guarantees match the psql path: the validated SQL runs inside a
``READ ONLY`` transaction with ``SET LOCAL statement_timeout`` and is always
rolled back, so no session state survives between queries.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import socket
import time
import weakref
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import psycopg
from psycopg import postgres
from psycopg.conninfo import make_conninfo
from psycopg.types.string import TextLoader
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

from db_gateway.postgres import (
    EXPLAIN_PREFIX,
    NOT_COUNTED_NOTE,
    WRAP_PREFIX,
    PsqlResult,
    TeleportAuthExpired,
    explain_result,
    rows_to_csv,
    validate_read_only_sql,
    wrap_query,
)

try:
    from db_gateway.log import get_logger
    logger = get_logger(module="integrations.pg_pool")
except Exception:  # pragma: no cover
    import logging as _logging
    logger = _logging.getLogger("integrations.pg_pool")  # type: ignore[assignment]


_CURSOR_NAME = "_db_gateway_cursor"
# Extra wall-clock budget on top of statement timeouts for acquiring a
# connection and network round trips.
_CLIENT_TIMEOUT_MARGIN_SECONDS = 15.0
# A connection failure this soon after checkout means the pooled connection was
# already dead (dropped while idle): retry once on a fresh connection right away,
# without draining the pool. Later failures keep the drain + delayed retry path.
_STALE_RETRY_WINDOW_SECONDS = 2.0
# How long that retry waits for a connection: a tunnel that is gone must fail
# fast here, the core retry loop still gets its own full attempt.
_STALE_RETRY_ACQUIRE_SECONDS = 5.0
# Floor for the liveness probe timeout (the RTT to the databases is ~0.2 s).
_MIN_PROBE_TIMEOUT_SECONDS = 1.0

# Set while keepalive takes a connection, so the pool's checkout check does not
# probe it as well (a dead connection there would make the pool grow).
_IN_KEEPALIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "db_gateway_pool_keepalive", default=False,
)
# Set while the immediate retry takes a connection: probe it whatever its idle
# time, so the retry never runs on another connection that died with the first
# (psycopg_pool discards a connection that fails the check and takes the next).
_FORCE_CHECK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "db_gateway_pool_force_check", default=False,
)


class StatementTimeout(TimeoutError):
    """The server cancelled the statement (statement_timeout).

    Still a TimeoutError (reported as QUERY_TIMEOUT), but distinct from the
    client-side deadline: the connection is healthy and goes back to the pool.
    """


@dataclass(frozen=True)
class PoolKey:
    host: str
    port: int
    user: str
    database: str


@dataclass(frozen=True)
class PoolSettings:
    min_size: int = 1
    max_size: int = 3
    max_idle_seconds: float = 240.0
    max_lifetime_seconds: float = 1800.0
    check_idle_seconds: float = 60.0
    acquire_timeout_seconds: float = 15.0
    connect_timeout_seconds: int = 10
    # Liveness probe (empty query) limit; a black-holed connection is dropped.
    probe_timeout_seconds: float = 5.0


def pool_settings_from_config(cfg: Any) -> PoolSettings:
    pg = cfg.postgres
    max_size = max(1, int(getattr(pg, "max_concurrent_queries", 3) or 3))
    return PoolSettings(
        min_size=max(0, min(int(getattr(pg, "pool_min_size", 1)), max_size)),
        max_size=max_size,
        max_idle_seconds=float(getattr(pg, "pool_max_idle_seconds", 240.0)),
        max_lifetime_seconds=float(getattr(pg, "pool_max_lifetime_seconds", 1800.0)),
        check_idle_seconds=float(getattr(pg, "pool_check_idle_seconds", 60.0)),
        acquire_timeout_seconds=float(getattr(pg, "pool_acquire_timeout_seconds", 15.0)),
        probe_timeout_seconds=max(
            _MIN_PROBE_TIMEOUT_SECONDS, float(getattr(pg, "pool_probe_timeout_seconds", 5.0)),
        ),
    )


class PoolManager:
    """One psycopg pool per (host, port, user, database)."""

    def __init__(self) -> None:
        self._pools: dict[PoolKey, AsyncConnectionPool] = {}
        # Pending pool.open(wait=True) per key, awaited outside the lock so a
        # slow tunnel for one database does not block queries to the others.
        self._opening: dict[PoolKey, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        self._last_used: "weakref.WeakKeyDictionary[Any, float]" = weakref.WeakKeyDictionary()
        self._created: "weakref.WeakKeyDictionary[Any, float]" = weakref.WeakKeyDictionary()
        self._type_names: dict[tuple[PoolKey, int, int], str] = {}
        self._connections_seen: dict[PoolKey, int] = {}

    async def pool_for(
        self,
        key: PoolKey,
        *,
        password: str,
        settings: PoolSettings,
    ) -> AsyncConnectionPool:
        async with self._lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = self._new_pool(key, password=password, settings=settings)
                self._pools[key] = pool
                self._connections_seen[key] = 0
                # Wait for the min_size connections: opening without waiting lets
                # the first query trigger a second, parallel handshake.
                opening = asyncio.create_task(
                    pool.open(wait=settings.min_size > 0, timeout=settings.acquire_timeout_seconds)
                )
                self._opening[key] = opening
                opening.add_done_callback(lambda task: self._finish_open(key, pool, task))
                logger.info(
                    "pg_pool_opened",
                    host=key.host, port=key.port, database=key.database,
                    min_size=settings.min_size, max_size=settings.max_size,
                )
            opening = self._opening.get(key)
        if opening is not None:
            await asyncio.shield(opening)
        return pool

    def _finish_open(self, key: PoolKey, pool: AsyncConnectionPool, task: asyncio.Task) -> None:
        failed = task.cancelled() or task.exception() is not None
        if self._opening.get(key) is not task:
            return
        self._opening.pop(key)
        if failed:
            self._pools.pop(key)
            asyncio.create_task(_close_pools([(key, pool)], "initial connections failed"))

    async def drain(self, key: PoolKey, reason: str, *, pool: AsyncConnectionPool) -> None:
        """Close ``pool`` if it is still the current pool for key.

        Callers always name the pool that failed: a query that failed on an old
        pool must not close a newer pool another query already created.
        """
        async with self._lock:
            current = self._pools.get(key)
            if current is None or current is not pool:
                return
            self._pools.pop(key, None)
            self._opening.pop(key, None)
        await _close_pools([(key, current)], reason)

    async def drain_port(self, port: int, reason: str) -> None:
        """Close every pool on ``port`` (its tunnel restarted: their connections are gone)."""
        async with self._lock:
            to_close = [(key, pool) for key, pool in self._pools.items() if key.port == int(port)]
            for key, _pool in to_close:
                self._pools.pop(key, None)
                self._opening.pop(key, None)
        await _close_pools(to_close, reason)

    async def close_all(self, reason: str = "shutdown") -> None:
        async with self._lock:
            to_close = self._detach_all_locked()
        await _close_pools(to_close, reason)

    def _detach_all_locked(self) -> list[tuple[PoolKey, AsyncConnectionPool]]:
        pools, self._pools = list(self._pools.items()), {}
        self._opening.clear()
        return pools

    def open_pools(self) -> list[PoolKey]:
        return list(self._pools)

    def has_started(self, key: PoolKey) -> bool:
        """The counter is initialized before opening and retained across failures and drains."""
        return key in self._connections_seen

    def new_connections(self, key: PoolKey, pool: AsyncConnectionPool) -> int:
        """Connections the pool created since the previous call for this key."""
        created = int(pool.get_stats().get("connections_num", 0))
        previous = self._connections_seen.get(key, 0)
        self._connections_seen[key] = created
        return max(0, created - previous)

    def _new_pool(self, key: PoolKey, *, password: str, settings: PoolSettings) -> AsyncConnectionPool:
        conninfo = make_conninfo(
            host=key.host,
            port=key.port,
            user=key.user,
            password=password or None,
            dbname=key.database,
            # `tsh proxy db --tunnel` already does mTLS; same as the psql path.
            sslmode="disable",
            connect_timeout=settings.connect_timeout_seconds,
            application_name="db-gateway",
            client_encoding="UTF8",
        )
        return AsyncConnectionPool(
            conninfo,
            min_size=settings.min_size,
            max_size=settings.max_size,
            max_idle=settings.max_idle_seconds,
            max_lifetime=settings.max_lifetime_seconds,
            timeout=settings.acquire_timeout_seconds,
            # No server-side prepared statements: in a pipeline psycopg records a
            # statement as prepared when it is sent, so one skipped after an
            # earlier error would stay in the cache and fail every later use on
            # this pooled connection ("prepared statement _pg3_N does not exist").
            kwargs={"autocommit": True, "prepare_threshold": None},
            configure=self._configure,
            check=self._make_check(settings.check_idle_seconds, settings.probe_timeout_seconds),
            # No `reset` callback: with one, returned connections go through a
            # background worker and are not immediately reusable, so the next
            # query would grow the pool (and pay a new handshake) instead.
            open=False,
            name=f"db-gateway-{key.database}-{key.port}",
        )

    async def _configure(self, conn: psycopg.AsyncConnection) -> None:
        # Return every value as PostgreSQL's text output (what psql prints), so
        # the csv/json results are identical whichever driver ran the query.
        for info in postgres.types:
            conn.adapters.register_loader(info.oid, TextLoader)
            array_oid = getattr(info, "array_oid", 0)
            if array_oid:
                conn.adapters.register_loader(array_oid, TextLoader)
        now = time.monotonic()
        self._created[conn] = now
        self._last_used[conn] = now

    def reused(self, conn: Optional[psycopg.AsyncConnection], since: float) -> bool:
        """True if ``conn`` already existed before ``since`` (taken from the pool, not new)."""
        return conn is not None and self._created.get(conn, since) < since

    def _make_check(self, check_idle_seconds: float, probe_timeout: float):
        async def check(conn: psycopg.AsyncConnection) -> None:
            # Probing every checkout would cost a round trip per query; only
            # connections not used or verified for a while are probed. With the
            # background keepalive running this is a safety net that rarely fires.
            if _IN_KEEPALIVE.get():
                return  # keepalive probes the connection itself
            idle = time.monotonic() - self._last_used.get(conn, 0.0)
            if idle >= check_idle_seconds or _FORCE_CHECK.get():
                await self._probe(conn, probe_timeout)

        return check

    async def _probe(self, conn: psycopg.AsyncConnection, timeout: float) -> None:
        """One empty query, bounded by ``timeout``; raises if the connection is unusable.

        On timeout the connection is closed rather than the query cancelled:
        cancelling makes psycopg send a server-side cancel and then wait (up to
        5 s) for a reply that a black-holed link never delivers.
        """
        task = asyncio.ensure_future(conn.execute(""))
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except BaseException:  # cancelled from outside: never leave the query running
            await _abandon(conn, task)
            raise
        if not done:
            await _abandon(conn, task)
            raise TimeoutError(f"liveness probe exceeded {timeout:g}s")
        task.result()
        self.touch(conn)

    async def keepalive(self, *, older_than: float, probe_timeout: float) -> None:
        """Probe idle pooled connections not used or verified for ``older_than`` seconds.

        Runs in the background (see maintenance.py) so that queries find verified
        connections and skip the checkout probe. Connections are taken one at a
        time and only while the pool reports one available, so this never makes
        the pool grow (psycopg_pool's own ``check()`` grows it to ``max_size``).
        A connection that fails or stalls is closed; the pool replaces it.
        """
        for key, pool in list(self._pools.items()):
            if key in self._opening or pool.min_size == 0:
                continue  # taking its last connection would stop max_idle shrinking it to 0
            try:
                available = int(pool.get_stats().get("pool_available", 0))
            except Exception:  # noqa: BLE001 - a closing pool
                continue
            for _ in range(available):
                stats = pool.get_stats()
                if stats.get("requests_waiting") or int(stats.get("pool_available", 0)) <= 0:
                    break  # a query took the rest: never wait (or grow the pool) here
                token = _IN_KEEPALIVE.set(True)
                try:
                    conn = await pool.getconn(timeout=probe_timeout)
                except (PoolTimeout, PoolClosed):
                    break
                finally:
                    _IN_KEEPALIVE.reset(token)
                try:
                    if time.monotonic() - self._last_used.get(conn, 0.0) >= older_than:
                        await self._probe(conn, probe_timeout)
                except Exception as e:  # noqa: BLE001 - any failure: drop the connection
                    logger.info("pg_pool_keepalive_dropped_connection", database=key.database,
                                port=key.port, error=f"{type(e).__name__}: {str(e).strip()[:200]}")
                    await conn.close()
                finally:
                    await pool.putconn(conn)

    def touch(self, conn: psycopg.AsyncConnection) -> None:
        self._last_used[conn] = time.monotonic()

    def cached_type_name(self, key: PoolKey, oid: int, typmod: int) -> Optional[str]:
        return self._type_names.get((key, oid, typmod))

    def cache_type_name(self, key: PoolKey, oid: int, typmod: int, name: str) -> None:
        self._type_names[(key, oid, typmod)] = name


async def _close_pools(pools: list[tuple[PoolKey, AsyncConnectionPool]], reason: str) -> None:
    for key, pool in pools:
        logger.warning("pg_pool_drained", database=key.database, port=key.port, reason=reason)
    await asyncio.gather(*(_close_quietly(pool) for _, pool in pools))


async def _close_quietly(pool: AsyncConnectionPool) -> None:
    try:
        await pool.close(timeout=5)
    except Exception as e:  # noqa: BLE001 - closing must never fail a query
        logger.warning("pg_pool_close_failed", error=str(e))


MANAGER = PoolManager()


def _shutdown_socket(conn: psycopg.AsyncConnection) -> None:
    """Shut the connection's socket down without closing its fd.

    A pending read then sees EOF and fails at once (no server-side cancel, which
    would wait on a dead link), and the fd cannot be reused by another socket
    while that read is still registered with the event loop.
    """
    try:
        dup = socket.socket(fileno=os.dup(conn.pgconn.socket))
    except Exception:  # noqa: BLE001 - already closed or broken
        return
    try:
        dup.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        dup.close()


async def _abandon(conn: psycopg.AsyncConnection, task: asyncio.Future) -> None:
    """Give up on ``conn`` with ``task`` (a query on it) still pending, then close it."""
    _shutdown_socket(conn)
    done, _ = await asyncio.wait({task}, timeout=1.0)
    if not done:  # should not happen after the shutdown; never hang here
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    elif not task.cancelled():
        task.exception()  # retrieved: no "exception was never retrieved" warning
    await conn.close()


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


class _StaleConnection(Exception):
    """The checked-out connection was already dead; retry once on a fresh one."""


def _stale(acquired: Optional[float]) -> bool:
    return acquired is not None and time.perf_counter() - acquired < _STALE_RETRY_WINDOW_SECONDS


def _is_connection_failure(error: BaseException, conn: Optional[psycopg.AsyncConnection]) -> bool:
    if isinstance(error, psycopg.errors.QueryCanceled):
        return False
    if conn is not None and conn.broken:
        return True
    return isinstance(error, psycopg.OperationalError) and getattr(error, "sqlstate", None) is None


# Attribute set on a psycopg error raised by a batch that contains the user's
# SQL: (user SQL body, 0-based offset of the body in the text sent to the server).
_SQL_CONTEXT_ATTR = "_db_gateway_sql_context"


def _remember_sql(error: BaseException, body: str, body_start: int) -> None:
    try:
        setattr(error, _SQL_CONTEXT_ATTR, (body, body_start))
    except Exception:  # noqa: BLE001 - only used to improve the message
        pass


def _position_lines(sql: str, position: int) -> list[str]:
    """psql-style ``LINE n: ...`` + caret for a 1-based character position."""
    before = sql[: position - 1]
    line_no = before.count("\n") + 1
    line_start = before.rfind("\n") + 1
    column = position - line_start
    line_end = sql.find("\n", line_start)
    line_text = sql[line_start:] if line_end < 0 else sql[line_start:line_end]
    window_start = max(0, column - 1 - 100)
    segment = line_text[window_start:window_start + 200]
    prefix = f"LINE {line_no}: " + ("..." if window_start else "")
    caret = " " * (len(prefix) + column - 1 - window_start) + "^"
    return [
        f"POSITION:  {position} (line {line_no}, column {column} of the submitted SQL)",
        prefix + segment,
        caret,
    ]


def _error_text(error: psycopg.Error) -> str:
    """psql-like error text: ERROR, DETAIL, HINT and the error position.

    Positions are reported relative to the caller's SQL (the server counts
    them in the wrapped statement the gateway actually sent).
    """
    diag = getattr(error, "diag", None)

    def field(name: str) -> Optional[str]:
        value = getattr(diag, name, None) if diag is not None else None
        return value.strip() if isinstance(value, str) and value.strip() else None

    text = field("message_primary") or str(error).strip() or type(error).__name__
    lines = [f"ERROR:  {text}"]
    detail = field("message_detail")
    if detail:
        lines.append(f"DETAIL:  {detail}")
    hint = field("message_hint")
    if hint:
        lines.append(f"HINT:  {hint}")
    position = field("statement_position")
    if position and position.isdigit():
        pos = int(position)
        context = getattr(error, _SQL_CONTEXT_ATTR, None)
        if context is None:
            lines.append(f"POSITION:  {pos}")
        else:
            body, body_start = context
            relative = pos - body_start
            if 1 <= relative <= len(body):
                lines.extend(_position_lines(body, relative))
    return "\n".join(lines)


async def _column_types(
    manager: PoolManager, key: PoolKey, conn: psycopg.AsyncConnection, pgresult: Any,
) -> list[str]:
    fields = [(pgresult.ftype(i), pgresult.fmod(i)) for i in range(pgresult.nfields)]
    missing = sorted({f for f in fields if manager.cached_type_name(key, *f) is None})
    if missing:
        cur = await conn.execute(
            "SELECT o, m, format_type(o, m) FROM unnest(%s::oid[], %s::int4[]) AS t(o, m)",
            ([o for o, _ in missing], [m for _, m in missing]),
        )
        for oid, typmod, name in await cur.fetchall():
            manager.cache_type_name(key, int(oid), int(typmod), name or "")
    return [manager.cached_type_name(key, *f) or "" for f in fields]


async def run_pool_query(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
    sql: str,
    timeout: float,
    max_rows: int,
    offset: int = 0,
    limit: int | None = None,
    count_timeout: float = 0,
    describe: bool = False,
    explain: bool = False,
    format: str = "csv",
    defer_csv: bool = False,
    deadline: float | None = None,
    settings: PoolSettings | None = None,
    manager: PoolManager | None = None,
) -> PsqlResult:
    """Execute one read-only query page on a pooled connection.

    Same contract as ``postgres.run_psql``: cursor in a READ ONLY transaction,
    ``MOVE offset`` -> ``FETCH limit+1`` -> ``MOVE ALL`` for ``total_rows``. The
    count runs only when requested (``count_timeout > 0``) and the page is full;
    otherwise the total is exact when the cursor ran out inside the page.

    ``explain=True`` runs ``EXPLAIN <validated SQL>`` (never ANALYZE, so the
    statement is planned but not executed) and returns the plan lines as rows of
    a ``QUERY PLAN`` column.

    Raises:
        PsqlSafetyError: SQL failed read-only validation
        TeleportAuthExpired: no usable connection (tunnel down, auth expired)
        asyncio.TimeoutError: statement timeout or client-side deadline
        RuntimeError: other query errors
    """
    body = validate_read_only_sql(sql)
    wrapped = wrap_query(body)
    validate_read_only_sql(wrapped)

    manager = manager or MANAGER
    settings = settings or PoolSettings()
    max_rows = max(1, int(max_rows))
    page_limit = max(1, min(int(limit) if limit else max_rows, max_rows))
    offset = max(0, int(offset or 0))
    count_timeout = max(0.0, float(count_timeout or 0))
    key = PoolKey(host=host, port=int(port), user=user, database=database)
    client_timeout = float(timeout) + count_timeout + _CLIENT_TIMEOUT_MARGIN_SECONDS
    if deadline is not None:
        client_timeout = min(client_timeout, deadline - time.monotonic())

    started = time.perf_counter()
    # No drain on the client deadline either: the cancelled connection comes
    # back to the pool in a non-idle state and psycopg_pool discards it alone.
    return await asyncio.wait_for(
        _run(
            manager, key, password=password, settings=settings,
            body=body, wrapped=wrapped, timeout=float(timeout), page_limit=page_limit,
            offset=offset, count_timeout=count_timeout, describe=describe,
            explain=explain, started=started, format=format, defer_csv=defer_csv,
        ),
        timeout=client_timeout,
    )


async def _run(
    manager: PoolManager,
    key: PoolKey,
    *,
    password: str,
    settings: PoolSettings,
    body: str,
    wrapped: str,
    timeout: float,
    page_limit: int,
    offset: int,
    count_timeout: float,
    describe: bool,
    explain: bool,
    started: float,
    format: str,
    defer_csv: bool,
) -> PsqlResult:
    reconnects = 0
    for attempt in range(2):
        try:
            result = await _run_once(
                manager, key, password=password, settings=settings,
                body=body, wrapped=wrapped, timeout=timeout, page_limit=page_limit,
                offset=offset, count_timeout=count_timeout, describe=describe,
                explain=explain, started=started, allow_stale_retry=attempt == 0,
                after_stale_retry=reconnects > 0, format=format, defer_csv=defer_csv,
            )
            result.timing_ms["pool_reconnects"] = float(reconnects)
            return result
        except _StaleConnection:
            reconnects += 1  # the pool discarded the dead connection; take another
        except PoolClosed as e:
            # A concurrent query reset this pool between lookup and checkout
            # (e.g. Teleport key rotation): take the new pool once.
            if attempt == 0:
                continue
            raise TeleportAuthExpired(
                f"connection reset: the connection pool for {key.database} was reset ({e})"
            ) from e
    raise AssertionError("unreachable")


async def _run_once(
    manager: PoolManager,
    key: PoolKey,
    *,
    password: str,
    settings: PoolSettings,
    body: str,
    wrapped: str,
    timeout: float,
    page_limit: int,
    offset: int,
    count_timeout: float,
    describe: bool,
    explain: bool,
    started: float,
    format: str,
    defer_csv: bool,
    allow_stale_retry: bool = False,
    after_stale_retry: bool = False,
) -> PsqlResult:
    conn: Optional[psycopg.AsyncConnection] = None
    pool: Optional[AsyncConnectionPool] = None
    acquired: Optional[float] = None
    attempt_started = time.monotonic()
    timing: dict[str, float] = {}
    acquire_timeout = (
        min(settings.acquire_timeout_seconds, _STALE_RETRY_ACQUIRE_SECONDS) if after_stale_retry else None
    )
    # The retry runs on a connection that was just verified (or is new), so a
    # connection failure there means the statement itself broke it.
    force_check = _FORCE_CHECK.set(after_stale_retry)
    try:
        pool = await manager.pool_for(key, password=password, settings=settings)
        async with pool.connection(timeout=acquire_timeout) as conn:
            _FORCE_CHECK.reset(force_check)
            force_check = None
            acquired = time.perf_counter()
            timing["pool_acquire_ms"] = _ms(acquired - started)
            timing["pool_new_connections"] = float(manager.new_connections(key, pool))
            if explain:
                work = _explain_page(
                    conn, body=body, timeout=timeout, page_limit=page_limit,
                    offset=offset, timing=timing, started=started,
                    format=format, defer_csv=defer_csv,
                )
            else:
                work = _query_page(
                    manager, key, conn, body=body, wrapped=wrapped, timeout=timeout,
                    page_limit=page_limit, offset=offset,
                    count_timeout=count_timeout, describe=describe,
                    timing=timing, started=started, format=format, defer_csv=defer_csv,
                )
            task = asyncio.create_task(work)
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await _abandon(conn, task)
                raise
            except Exception:
                await _cleanup_after_error(conn)
                raise
            finally:
                manager.touch(conn)
    except PoolClosed:
        raise  # subclass of OperationalError; the caller retries with the new pool
    except PoolTimeout as e:
        # pool is None when pool_for itself failed; it already drained its pool.
        if pool is not None:
            await manager.drain(key, "no connection within acquire timeout", pool=pool)
        raise TeleportAuthExpired(
            f"could not connect to server: no PostgreSQL connection to {key.host}:{key.port} "
            f"within {acquire_timeout or settings.acquire_timeout_seconds:g}s ({e})"
        ) from e
    except psycopg.errors.QueryCanceled as e:
        raise StatementTimeout(_error_text(e)) from e
    except psycopg.Error as e:
        if _is_connection_failure(e, conn):
            # Only a connection taken from the pool can have died while idle; one
            # opened for this attempt was broken by the statement or the server.
            if allow_stale_retry and _stale(acquired) and manager.reused(conn, attempt_started):
                logger.info("pg_pool_stale_connection_retry", database=key.database, port=key.port,
                            error=str(e).strip()[:200])
                raise _StaleConnection() from e
            if pool is not None:
                await manager.drain(key, f"connection failure: {str(e).strip()[:200]}", pool=pool)
            error = TeleportAuthExpired(f"connection reset: {str(e).strip()}")
            if after_stale_retry and acquired is not None:
                # The statement already ran twice and broke both connections: do
                # not let the core retry loop run it a third time.
                error.retryable = False  # type: ignore[attr-defined]
            raise error from e
        raise RuntimeError(_error_text(e)) from e
    except OSError as e:
        if pool is not None:
            await manager.drain(key, f"connection failure: {e}", pool=pool)
        raise TeleportAuthExpired(f"Connection refused: {e}") from e
    finally:
        if force_check is not None:  # checkout failed before the block reset it
            _FORCE_CHECK.reset(force_check)


# Releases session-level advisory locks. ROLLBACK undoes session GUCs and SET
# ROLE but not these locks, and the SQL validator cannot see every way to take
# one (e.g. application functions),
# so every pooled query ends with this before the connection is reused.
_UNLOCK_ALL = "SELECT pg_advisory_unlock_all()"


async def _results(cur: psycopg.AsyncCursor) -> list[tuple[str, int, Optional[list[list[Any]]], Any, Any]]:
    """(status, rowcount, rows, description, pgresult) for every statement in a batch."""
    out = []
    while True:
        rows = [list(row) for row in await cur.fetchall()] if cur.description is not None else None
        out.append((cur.statusmessage or "", cur.rowcount, rows, cur.description, cur.pgresult))
        if not cur.nextset():
            return out


async def _cleanup_after_error(conn: psycopg.AsyncConnection) -> None:
    """Leave the connection idle with no advisory locks, or close it.

    Only runs when a batch failed before its trailing unlock + ROLLBACK, so the
    normal path pays no extra round trip.
    """
    if conn.closed or conn.broken:
        return
    try:
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            await conn.execute("ROLLBACK")
        await conn.execute(_UNLOCK_ALL)
    except Exception as e:  # noqa: BLE001 - a connection we cannot clean is dropped
        logger.warning("pg_pool_cleanup_failed_closing_connection", error=str(e)[:200])
        await conn.close()


async def _query_page(
    manager: PoolManager,
    key: PoolKey,
    conn: psycopg.AsyncConnection,
    *,
    body: str,
    wrapped: str,
    timeout: float,
    page_limit: int,
    offset: int,
    count_timeout: float,
    describe: bool,
    timing: dict[str, float],
    started: float,
    format: str,
    defer_csv: bool,
) -> PsqlResult:
    """One page in one round trip, or two when a count was requested.

    Without a count (``count_timeout <= 0``) a single batch:
    ``BEGIN READ ONLY; SET LOCAL statement_timeout; DECLARE; [MOVE offset;] FETCH;
    SELECT pg_advisory_unlock_all(); ROLLBACK``. If a statement fails the rest of
    the batch is skipped and ``_cleanup_after_error`` rolls back and unlocks.

    With a count, the unlock + ROLLBACK wait for the FETCH result:
    1. ``BEGIN READ ONLY; SET LOCAL statement_timeout; DECLARE; [MOVE offset;] FETCH``
    2. ``[SET LOCAL statement_timeout; MOVE ALL;] SELECT pg_advisory_unlock_all(); ROLLBACK``

    Each batch is one simple-query message; the validated body cannot contain a
    second statement and is wrapped with newlines so a trailing ``--`` comment
    cannot swallow what follows.
    """
    cur = conn.cursor()
    query_started = time.perf_counter()
    batch = [
        "BEGIN TRANSACTION READ ONLY",
        f"SET LOCAL statement_timeout = {int(timeout * 1000)}",
        f"DECLARE {_CURSOR_NAME} NO SCROLL CURSOR FOR {wrapped}",
    ]
    if offset > 0:
        batch.append(f"MOVE FORWARD {int(offset)} IN {_CURSOR_NAME}")
    batch.append(f"FETCH FORWARD {page_limit + 1} FROM {_CURSOR_NAME}")
    fetch_index = len(batch) - 1
    single_batch = count_timeout <= 0
    if single_batch:
        batch += [_UNLOCK_ALL, "ROLLBACK"]
    sent = ";\n".join(batch)
    try:
        await cur.execute(sent)
    except psycopg.Error as e:
        _remember_sql(e, body, sent.index(wrapped) + len(WRAP_PREFIX))
        raise
    results = await _results(cur)
    skipped = max(0, results[3][1]) if offset > 0 else 0
    _status, _count, fetched_rows, description, pgresult = results[fetch_index]
    data_rows = fetched_rows or []
    columns = [col.name for col in description or []]
    timing["query_ms"] = _ms(time.perf_counter() - query_started)

    column_types: list[str] | None = None
    if describe and pgresult is not None:
        # Gateway-owned catalog lookup (format_type); after the single batch it
        # runs outside the transaction, which is fine for a fixed read-only SELECT.
        describe_started = time.perf_counter()
        column_types = await _column_types(manager, key, conn, pgresult)
        timing["describe_ms"] = _ms(time.perf_counter() - describe_started)

    fetched = len(data_rows)
    has_more = fetched > page_limit
    rows = data_rows[:page_limit]
    total_rows: int | None = None
    total_note: str | None = None
    if not has_more:
        # Cursor exhausted inside this page: exact total without counting.
        total_rows = skipped + fetched
    elif single_batch:
        total_note = NOT_COUNTED_NOTE
    if single_batch:
        return _page_result(columns, rows, column_types, has_more, total_rows, total_note,
                            skipped, timing, started, format=format, defer_csv=defer_csv)

    if not has_more:
        finish = [_UNLOCK_ALL, "ROLLBACK"]
    else:
        finish = [
            f"SET LOCAL statement_timeout = {int(count_timeout * 1000)}",
            f"MOVE FORWARD ALL IN {_CURSOR_NAME}",
            _UNLOCK_ALL,
            "ROLLBACK",
        ]

    finish_started = time.perf_counter()
    counting = len(finish) == 4
    try:
        await cur.execute(";\n".join(finish))
        finished = await _results(cur)
        if counting:
            total_rows = skipped + fetched + max(0, finished[1][1])
    except psycopg.errors.QueryCanceled:
        if not counting:
            raise
        total_note = f"计数超时（超过 {count_timeout:g}s），总行数未知；可加过滤条件或用 next_offset 继续翻页"
        await _cleanup_after_error(conn)
    except psycopg.Error as e:
        if not counting or _is_connection_failure(e, conn):
            raise
        total_note = f"计数阶段失败，总行数未知：{_error_text(e)}"
        await _cleanup_after_error(conn)
    timing["count_ms" if counting else "finish_ms"] = _ms(time.perf_counter() - finish_started)
    return _page_result(columns, rows, column_types, has_more, total_rows, total_note,
                        skipped, timing, started, format=format, defer_csv=defer_csv)


def _page_result(
    columns: list[str],
    rows: list[list[Any]],
    column_types: list[str] | None,
    has_more: bool,
    total_rows: int | None,
    total_note: str | None,
    skipped: int,
    timing: dict[str, float],
    started: float,
    *,
    format: str,
    defer_csv: bool,
) -> PsqlResult:
    parse_started = time.perf_counter()
    csv_text = rows_to_csv(columns, rows) if columns and format == "csv" and not defer_csv else ""
    timing["parse_ms"] = _ms(time.perf_counter() - parse_started)
    elapsed = time.perf_counter() - started
    return PsqlResult(
        csv=csv_text,
        row_count=len(rows),
        elapsed_ms=int(elapsed * 1000),
        truncated=has_more,
        columns=columns,
        rows=rows,
        column_types=column_types,
        has_more=has_more,
        total_rows=total_rows,
        total_rows_note=total_note,
        offset_skipped=skipped,
        timing_ms=timing,
    )


async def _explain_page(
    conn: psycopg.AsyncConnection,
    *,
    body: str,
    timeout: float,
    page_limit: int,
    offset: int,
    timing: dict[str, float],
    started: float,
    format: str,
    defer_csv: bool,
) -> PsqlResult:
    """``EXPLAIN`` (no ANALYZE: plans only, never executes) in one round trip."""
    head = [
        "BEGIN TRANSACTION READ ONLY",
        f"SET LOCAL statement_timeout = {int(timeout * 1000)}",
    ]
    prefix = ";\n".join(head) + ";\n" + EXPLAIN_PREFIX
    # Newline before ';' so a trailing "--" comment cannot swallow what follows.
    sent = prefix + body + "\n;\n" + ";\n".join([_UNLOCK_ALL, "ROLLBACK"])
    cur = conn.cursor()
    query_started = time.perf_counter()
    try:
        await cur.execute(sent)
    except psycopg.Error as e:
        _remember_sql(e, body, len(prefix))
        raise
    results = await _results(cur)
    timing["query_ms"] = _ms(time.perf_counter() - query_started)
    _status, _count, plan_rows, description, _pgresult = results[2]
    columns = [col.name for col in description or []] or ["QUERY PLAN"]
    rows = [["" if v is None else str(v) for v in row] for row in plan_rows or []]
    return explain_result(
        columns, rows, offset=offset, page_limit=page_limit,
        elapsed_ms=int((time.perf_counter() - started) * 1000), timing=timing,
        format=format, defer_csv=defer_csv,
    )


async def _metadata_rows(
    conn: psycopg.AsyncConnection, queries: Sequence[tuple[str, Any]], timeout: float,
) -> list[list[list[Any]]]:
    """All queries in one READ ONLY transaction, sent as one pipeline (one round trip).

    If a statement fails, the server skips the rest of the pipeline (ROLLBACK
    included) and psycopg raises, inside the block or when leaving it; callers
    then run ``_cleanup_after_error`` (pool) or close the connection (one-off).
    Pooled connections never use server-side prepared statements (see
    ``_new_pool``), so a skipped statement leaves no stale prepared-statement
    cache behind.
    """
    async with conn.pipeline():
        await conn.execute("BEGIN TRANSACTION READ ONLY")
        await conn.execute(f"SET LOCAL statement_timeout = {int(timeout * 1000)}")
        cursors = [await conn.execute(sql, params) for sql, params in queries]
        await conn.execute("ROLLBACK")
    return [[list(row) for row in await cur.fetchall()] for cur in cursors]


async def run_metadata_query(*, sql: str, params: Any = None, **kwargs: Any) -> list[list[Any]]:
    """One catalog query; see ``run_metadata_queries``."""
    (rows,) = await run_metadata_queries(queries=[(sql, params)], **kwargs)
    return rows


async def run_metadata_queries(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
    queries: Sequence[tuple[str, Any]],
    timeout: float = 5.0,
    use_pool: bool = True,
    settings: PoolSettings | None = None,
    manager: PoolManager | None = None,
) -> list[list[list[Any]]]:
    """Run trusted, parameterized catalog queries (READ ONLY, statement_timeout).

    Every ``(sql, params)`` runs in one transaction and one round trip; the
    result is one row list per query, in order. ``sql`` must be gateway-owned
    text (e.g. ``schema_info.COLUMNS_SQL``); caller input only ever travels in
    ``params`` as bind parameters. With ``use_pool=False`` (psql driver) a
    one-off connection is opened and closed.

    Raises TeleportAuthExpired for connection failures, StatementTimeout /
    asyncio.TimeoutError for timeouts and RuntimeError for other errors.
    """
    queries = list(queries)
    settings = settings or PoolSettings()
    key = PoolKey(host=host, port=int(port), user=user, database=database)
    manager = manager or MANAGER
    # statement_timeout applies to each statement, so the batch may use it per query.
    deadline = float(timeout) * max(1, len(queries)) + settings.acquire_timeout_seconds + 5

    async def pooled() -> list[list[list[Any]]]:
        stale_retried = False
        for attempt in range(2):
            pool: Optional[AsyncConnectionPool] = None
            conn: Optional[psycopg.AsyncConnection] = None
            acquired: Optional[float] = None
            attempt_started = time.monotonic()
            acquire_timeout = (
                min(settings.acquire_timeout_seconds, _STALE_RETRY_ACQUIRE_SECONDS) if stale_retried else None
            )
            force_check = _FORCE_CHECK.set(stale_retried)
            try:
                pool = await manager.pool_for(
                    key, password=password, settings=settings,
                )
                async with pool.connection(timeout=acquire_timeout) as conn:
                    _FORCE_CHECK.reset(force_check)
                    force_check = None
                    acquired = time.perf_counter()
                    try:
                        return await _metadata_rows(conn, queries, timeout)
                    except Exception:
                        await _cleanup_after_error(conn)
                        raise
                    finally:
                        manager.touch(conn)
            except PoolClosed as e:
                if attempt == 0:
                    continue
                raise TeleportAuthExpired(f"connection reset: {e}") from e
            except PoolTimeout as e:
                if pool is not None:
                    await manager.drain(key, "no connection within acquire timeout", pool=pool)
                raise TeleportAuthExpired(
                    f"could not connect to server: no PostgreSQL connection to "
                    f"{key.host}:{key.port} ({e})"
                ) from e
            except psycopg.errors.QueryCanceled as e:
                raise StatementTimeout(_error_text(e)) from e
            except psycopg.Error as e:
                if _is_connection_failure(e, conn):
                    if attempt == 0 and _stale(acquired) and manager.reused(conn, attempt_started):
                        # Dead at checkout: the pool discarded it; retry on a fresh one.
                        logger.info("pg_pool_stale_connection_retry", database=key.database,
                                    port=key.port, error=str(e).strip()[:200])
                        stale_retried = True
                        continue
                    if pool is not None:
                        await manager.drain(key, f"connection failure: {str(e).strip()[:200]}", pool=pool)
                    raise TeleportAuthExpired(f"connection reset: {str(e).strip()}") from e
                raise RuntimeError(_error_text(e)) from e
            except OSError as e:
                if pool is not None:
                    await manager.drain(key, f"connection failure: {e}", pool=pool)
                raise TeleportAuthExpired(f"Connection refused: {e}") from e
            finally:
                if force_check is not None:
                    _FORCE_CHECK.reset(force_check)
        raise AssertionError("unreachable")

    async def one_off() -> list[list[list[Any]]]:
        try:
            conn = await psycopg.AsyncConnection.connect(
                make_conninfo(
                    host=host, port=int(port), user=user, password=password or None,
                    dbname=database, sslmode="disable",
                    connect_timeout=settings.connect_timeout_seconds,
                    application_name="db-gateway", client_encoding="UTF8",
                ),
                autocommit=True,
            )
        except (psycopg.OperationalError, OSError) as e:
            raise TeleportAuthExpired(f"could not connect to server: {str(e).strip()}") from e
        try:
            return await _metadata_rows(conn, queries, timeout)
        except psycopg.errors.QueryCanceled as e:
            raise StatementTimeout(_error_text(e)) from e
        except psycopg.Error as e:
            if _is_connection_failure(e, conn):
                raise TeleportAuthExpired(f"connection reset: {str(e).strip()}") from e
            raise RuntimeError(_error_text(e)) from e
        finally:
            await conn.close()

    return await asyncio.wait_for(pooled() if use_pool else one_off(), timeout=deadline)

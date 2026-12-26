"""Opt-in SQL reuse must preserve query policy, time bounds, identity and auditing."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from db_gateway import core, query_cache
from db_gateway.config import AppConfig
from db_gateway.postgres import PsqlResult, TeleportAuthExpired


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    cfg = AppConfig()
    cfg.postgres.driver = "pool"
    cfg.postgres.teleport_db_prod = "unit"
    cfg.postgres.teleport_retry_attempts = 0
    cfg.db_gateway.audit_log_dir = str(tmp_path)
    state = SimpleNamespace(cfg=cfg, value="a", calls=0, valid=True, more=False)
    state.session = SimpleNamespace(generation=1, usable=lambda: state.valid)
    state.daemon = SimpleNamespace(starts=1)
    state.tunnel = AsyncMock(return_value=cfg.postgres.tunnel_port_prod)
    monkeypatch.setattr(query_cache.SESSION, "current", lambda: state.session)
    monkeypatch.setattr(query_cache, "tunnel_daemon", lambda database: state.daemon)
    monkeypatch.setattr(core, "tunnel_daemon", lambda database: state.daemon)
    monkeypatch.setattr(core, "ensure_tunnel", state.tunnel)

    async def query(**kwargs):
        state.calls += 1
        if isinstance(state.value, BaseException):
            raise state.value
        return PsqlResult(csv="", columns=["x"], rows=[[state.value]], row_count=1, elapsed_ms=42,
                          truncated=state.more, has_more=state.more, column_types=["text"],
                          timing_ms={"query_ms": 41})

    async def read(**options):
        args = dict(sql="SELECT 'a' AS x", database="prod", output_format="json", max_age_ms=5000)
        return await core.execute_gateway_query(cfg=state.cfg, **(args | options))

    monkeypatch.setattr(core, "run_pool_query", query)
    monkeypatch.setattr(query_cache, "PAGES", query_cache.QueryCache())
    state.read = read
    yield state
    query_cache.PAGES.clear()


async def test_hits_are_isolated_and_still_checked_and_audited(gateway, tmp_path):
    first = await gateway.read()
    first.rows[0][0] = "mutated"
    gateway.value = "b"
    second = await gateway.read()
    assert second.rows == [["a"]] and second.elapsed_ms == 0
    assert second.timing_ms["cache_hit"] == 1 and 0 <= second.timing_ms["cache_age_ms"] <= 5000
    assert "query_ms" not in second.timing_ms
    assert gateway.tunnel.await_count == 2 and gateway.calls == 1
    assert (await gateway.read(sql="DELETE FROM t")).code == "SQL_SAFETY_ERROR"
    assert gateway.calls == 1
    assert (await gateway.read(max_age_ms=None)).rows == [["b"]]
    assert (await gateway.read()).rows == [["b"]]
    assert gateway.calls == 3
    audit = [json.loads(line) for line in core._audit_path(gateway.cfg).read_text().splitlines()]
    assert [a["status"] for a in audit] == ["OK", "OK", "REJECTED_SQL_SAFETY", "OK", "OK"]
    assert audit[1]["timing_ms"]["cache_hit"] == 1 and audit[1]["max_age_ms"] == 5000
    assert "max_age_ms" not in audit[3]


async def test_readiness_and_scope_change(gateway):
    await gateway.read()
    gateway.value = "b"
    gateway.daemon.starts += 1
    assert (await gateway.read()).rows == [["b"]]
    gateway.value = "c"
    gateway.session = SimpleNamespace(generation=2, usable=lambda: gateway.valid)
    assert (await gateway.read()).rows == [["c"]]
    gateway.value = "d"
    gateway.valid = False
    assert (await gateway.read()).rows == [["d"]]
    gateway.valid = True
    await gateway.read()
    gateway.tunnel.side_effect = TeleportAuthExpired("offline")
    assert (await gateway.read()).code == "TELEPORT_EXPIRED"
    assert not query_cache.PAGES.pages


@pytest.mark.parametrize("change", ["session", "tunnel"])
async def test_old_inflight_result_cannot_populate_new_scope(gateway, monkeypatch, change):
    opened, release = asyncio.Event(), asyncio.Event()
    query = core.run_pool_query

    async def pause_first(**kwargs):
        result = await query(**kwargs)
        if gateway.calls == 1:
            opened.set()
            await release.wait()
        return result

    monkeypatch.setattr(core, "run_pool_query", pause_first)
    pending = asyncio.create_task(gateway.read())
    try:
        await asyncio.wait_for(opened.wait(), 2)
        if change == "session":
            gateway.session = SimpleNamespace(generation=2, usable=lambda: True)
        else:
            gateway.daemon.starts += 1
        gateway.value = "b"
        assert (await asyncio.wait_for(gateway.read(), 2)).rows == [["b"]]
    finally:
        release.set()
        first = await pending
    assert first.rows == [["a"]]
    assert (await gateway.read()).rows == [["b"]] and gateway.calls == 2


async def test_different_query_role_or_budget_cannot_hit(gateway):
    await gateway.read()
    for args in ({"output_format": "csv"}, {"limit": 20}, {"sql": "SELECT 'b' AS x"},
                 {"max_cell_chars": 6}, {"max_response_bytes": 4096}):
        assert (await gateway.read(**args)).timing_ms["cache_hit"] == 0
    gateway.cfg.postgres.user = "other"
    assert (await gateway.read()).timing_ms["cache_hit"] == 0
    gateway.cfg = gateway.cfg.model_copy()
    assert (await gateway.read()).timing_ms["cache_hit"] == 0


@pytest.mark.parametrize("args", [
    {"offset": 1}, {"explain": True}, {"count_total": True}, {"max_age_ms": 0}, {"max_age_ms": None},
])
async def test_nonreusable_reads_are_always_live(gateway, args):
    for _ in range(2):
        assert (await gateway.read(**args)).success
    assert gateway.calls == 2 and not query_cache.PAGES.pages


async def test_partial_truncated_oversized_and_failed_results_not_cached(gateway):
    gateway.more = True
    assert (await gateway.read()).has_more
    gateway.more = False
    gateway.value = "long"
    assert (await gateway.read(max_cell_chars=2)).warnings
    gateway.value = "x" * 70000
    assert (await gateway.read(max_cell_chars=80000)).success
    gateway.value = RuntimeError("failed")
    assert (await gateway.read()).code == "QUERY_ERROR"
    assert not query_cache.PAGES.pages


async def test_age_bound_and_cleanup(gateway):
    for value in (-1, 60001, True, "later", 3.3):
        assert (await gateway.read(max_age_ms=value)).code == "INVALID_ARGUMENT"
    await gateway.read(max_age_ms=500)
    await asyncio.sleep(.015)
    assert (await gateway.read(max_age_ms=5)).timing_ms["cache_hit"] == 0
    await asyncio.sleep(.025)
    assert not query_cache.PAGES.pages
    await gateway.read(max_age_ms=5)
    await asyncio.sleep(.025)
    assert (await gateway.read(max_age_ms=5000)).timing_ms["cache_hit"] == 0


async def test_cardinality_and_eviction(gateway):
    for i in range(40):
        await gateway.read(sql=f"SELECT {i}")
    cache = query_cache.PAGES
    assert len(cache.pages) == 32
    assert sum(len(p.payload) for p in cache.pages.values()) <= 2 * 1024 * 1024
    assert (await gateway.read(sql="SELECT 39")).timing_ms["cache_hit"] == 1
    assert (await gateway.read(sql="SELECT 0")).timing_ms["cache_hit"] == 0

from __future__ import annotations

import httpx
import pytest

from signoz_mcp.upstream import classify_exception, classify_response


@pytest.mark.parametrize(("status", "body", "kind"), [
    (200, {"data": {"result": []}}, "ok"),
    (200, {"status": "success", "data": {}}, "ok"),
    (200, {"status": "error", "errorType": "bad_data", "error": "x"}, "rejected"),
    (200, "<html>challenge</html>", "rejected"),
    (400, {"status": "error", "errorType": "bad_data", "error": "syntax"}, "rejected"),
    (500, {"status": "error", "errorType": "internal", "error": "memory limit"}, "rejected"),
    (503, {"status": "error", "errorType": "timeout", "error": "deadline"}, "timeout"),
    (500, {"status": "error", "errorType": "canceled", "error": "ctx"}, "timeout"),
    (504, "<html>gateway timeout</html>", "timeout"),
    (524, "", "timeout"),
    (408, "", "timeout"),
    (401, "unauthorized", "rejected"),
    (429, "", "rejected"),
    (502, "<html>bad gateway</html>", "gateway"),
    (500, [1, 2], "gateway"),
    (522, "", "gateway"),
    (302, "", "gateway"),
])
def test_classify_response(status, body, kind):
    if isinstance(body, str):
        response = httpx.Response(status, text=body)
    else:
        response = httpx.Response(status, json=body)
    assert classify_response(response) == kind


@pytest.mark.parametrize(("exc", "kind"), [
    (httpx.PoolTimeout("p"), "pool_timeout"), (httpx.ReadTimeout("r"), "timeout"),
    (httpx.ConnectTimeout("c"), "timeout"), (TimeoutError(), "timeout"),
    (httpx.ConnectError("c"), "unreachable"), (httpx.RemoteProtocolError("p"), "unreachable"),
])
def test_classify_exception(exc, kind):
    assert classify_exception(exc) == kind


import logging

from signoz_mcp.upstream import UpstreamState


def test_breaker_opens_after_three_counted_failures_and_notifies():
    state = UpstreamState(breaker_failures=3)
    events = []
    state.subscribe(events.append)
    state.record_query("unreachable")
    state.record_query("gateway")
    assert not state.breaker_open
    state.record_probe("timeout", code="SZ_TIMEOUT", error="sz timed out after 5s")
    assert state.breaker_open and events == [True]
    assert "sz timed out after 5s" in state.unavailable_error()
    assert "3 consecutive failures" in state.unavailable_error()


def test_query_read_timeouts_neither_count_nor_reset():
    state = UpstreamState(breaker_failures=3)
    state.record_query("unreachable")
    state.record_query("unreachable")
    state.record_query("timeout")
    assert not state.breaker_open
    state.record_query("gateway")
    assert state.breaker_open

    other = UpstreamState(breaker_failures=3)
    for _ in range(5):
        other.record_query("timeout")
    assert not other.breaker_open
    for _ in range(3):
        other.record_query("timeout", connect_timeout=True)
    assert other.breaker_open


@pytest.mark.parametrize("record", ["record_query", "record_probe"])
@pytest.mark.parametrize("kind", ["ok", "rejected"])
def test_any_response_closes_the_breaker(record, kind):
    state = UpstreamState(breaker_failures=3)
    events = []
    state.subscribe(events.append)
    for _ in range(3):
        state.record_query("unreachable")
    assert state.breaker_open
    getattr(state, record)(kind)
    assert not state.breaker_open and events == [True, False]
    state.record_query("unreachable")
    state.record_query("unreachable")
    assert not state.breaker_open


def test_breaker_can_be_disabled():
    state = UpstreamState(breaker_failures=0)
    for _ in range(10):
        state.record_query("unreachable")
    assert not state.breaker_open


def test_ready_follows_the_last_probe():
    state = UpstreamState()
    assert (state.ready, state.probe_failing, state.snapshot()["signoz"]) == (False, False, "starting")
    assert state.snapshot()["probe"] is None
    state.record_probe("ok")
    assert (state.ready, state.snapshot()["signoz"]) == (True, "ok")
    state.record_probe("rejected", code="SZ_BAD_JSON", error="invalid")
    assert (state.ready, state.probe_failing, state.breaker_open) == (False, True, False)
    snap = state.snapshot()
    assert snap["probe"]["code"] == "SZ_BAD_JSON" and snap["signoz"] == "failing"
    assert snap["breaker"] == "closed"


def test_probe_transitions_are_logged_once(caplog):
    now = [100.0]
    state = UpstreamState(clock=lambda: now[0])
    with caplog.at_level(logging.WARNING, logger="signoz_mcp.runtime"):
        state.record_probe("timeout", code="SZ_TIMEOUT", error="sz timed out after 5s")
        state.record_probe("timeout", code="SZ_TIMEOUT", error="sz timed out after 5s")
        now[0] += 42
        state.record_probe("ok")
    lines = [r.getMessage() for r in caplog.records if r.name == "signoz_mcp.runtime"]
    assert len(lines) == 2
    assert "SZ_TIMEOUT" in lines[0] and "sz timed out after 5s" in lines[0]
    assert "recovered" in lines[1] and "42" in lines[1]


def test_breaker_transitions_are_logged(caplog):
    state = UpstreamState(breaker_failures=1)
    with caplog.at_level(logging.WARNING, logger="signoz_mcp.runtime"):
        state.record_query("unreachable")
        state.record_query("unreachable")
        state.record_query("ok")
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2 and "open" in lines[0] and "closed" in lines[1]


import asyncio

from signoz_mcp.upstream import Prober


def _counting_probe(state: UpstreamState, outcomes=None):
    """A probe that records the next outcome on `state`; "ok" once outcomes run out."""
    calls = {"count": 0}
    outcomes = list(outcomes or [])

    async def probe():
        calls["count"] += 1
        outcome = outcomes.pop(0) if outcomes else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "ok":
            state.record_probe("ok")
        else:
            state.record_probe(outcome, code="SZ_TIMEOUT", error="sz timed out after 5s")

    return probe, calls


async def test_prober_probes_immediately_then_at_the_interval():
    state = UpstreamState()
    probe, calls = _counting_probe(state)
    prober = Prober(probe, state, interval=0.05, retry_interval=0.01)
    prober.start()
    try:
        await asyncio.sleep(0.02)
        assert calls["count"] == 1
        await asyncio.sleep(0.11)
        assert calls["count"] >= 3
    finally:
        await prober.stop()


async def test_prober_speeds_up_after_a_failed_probe():
    state = UpstreamState()
    probe, calls = _counting_probe(state, ["timeout"] * 100)
    prober = Prober(probe, state, interval=10, retry_interval=0.02)
    prober.start()
    try:
        await asyncio.sleep(0.2)
        assert calls["count"] >= 4
    finally:
        await prober.stop()


async def test_prober_probes_at_once_when_the_breaker_opens():
    state = UpstreamState()
    probe, calls = _counting_probe(state)
    prober = Prober(probe, state, interval=10, retry_interval=10)
    prober.start()
    try:
        await asyncio.sleep(0.01)
        assert calls["count"] == 1
        for _ in range(3):
            state.record_query("unreachable")
        await asyncio.sleep(0.1)
        assert calls["count"] >= 2
    finally:
        await prober.stop()


async def test_prober_survives_a_probe_that_raises(caplog):
    state = UpstreamState()
    probe, calls = _counting_probe(state, [RuntimeError("boom")])
    prober = Prober(probe, state, interval=0.02, retry_interval=0.02)
    with caplog.at_level(logging.ERROR, logger="signoz_mcp.runtime"):
        prober.start()
        try:
            await asyncio.sleep(0.1)
            assert calls["count"] >= 2
            assert not prober.stopped_unexpectedly
        finally:
            await prober.stop()
    assert any("boom" in (r.exc_text or r.getMessage()) for r in caplog.records)


async def test_stop_is_not_reported_as_unexpected():
    state = UpstreamState()
    probe, _ = _counting_probe(state)
    prober = Prober(probe, state, interval=10, retry_interval=10)
    assert prober.task is None
    prober.start()
    await asyncio.sleep(0)
    await prober.stop()
    assert prober.task is not None and prober.task.done()
    assert not prober.stopped_unexpectedly


async def test_a_cancelled_loop_is_reported_as_unexpected():
    state = UpstreamState()
    probe, _ = _counting_probe(state)
    prober = Prober(probe, state, interval=10, retry_interval=10)
    prober.start()
    await asyncio.sleep(0)
    prober.task.cancel()
    await asyncio.sleep(0)
    assert prober.stopped_unexpectedly
    await prober.stop()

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

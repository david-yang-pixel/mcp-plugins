from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from signoz_mcp.transport import read_progress_token, respond

RESULT = {"jsonrpc": "2.0", "id": 7, "result": {"ok": True, "text": "中文"}}


def _app(work, *, heartbeat: float, stream: bool, progress_token=None) -> Starlette:
    async def endpoint(request):
        await request.body()
        return await respond(
            request, work, request_id=7, heartbeat_seconds=heartbeat,
            stream=stream, progress_token=progress_token,
        )

    return Starlette(routes=[Route("/", endpoint, methods=["POST"])])


def _work_taking(seconds: float):
    async def work():
        await asyncio.sleep(seconds)
        return RESULT

    return work


async def _post(app: Starlette) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/", json={})


def _data_messages(text: str) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in text.split("\n") if line.startswith("data: ")]


def _final_message(response: httpx.Response) -> dict:
    return [m for m in _data_messages(response.text) if "method" not in m][-1]


async def _asgi_call(app: Starlette, *, disconnect_after: float) -> list[dict]:
    """Call the app directly; the client goes away disconnect_after seconds after the call starts."""
    disconnect_at = time.monotonic() + disconnect_after
    body_sent = False
    messages: list[dict] = []

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.sleep(max(0.0, disconnect_at - time.monotonic()))
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/", "raw_path": b"/", "root_path": "",
        "query_string": b"", "headers": [(b"content-type", b"application/json")],
        "server": ("test", 80), "client": ("client", 1234),
    }
    await app(scope, receive, send)
    return messages


def _cancellable_work(cancelled: asyncio.Event):
    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return RESULT

    return work


async def test_fast_work_returns_plain_json_even_to_streaming_clients():
    response = await _post(_app(_work_taking(0), heartbeat=0.2, stream=True))
    assert response.headers["content-type"].startswith("application/json") and response.json() == RESULT


async def test_slow_work_becomes_an_event_stream_with_pings_and_one_final_message():
    response = await _post(_app(_work_taking(0.18), heartbeat=0.05, stream=True))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no" and response.headers["cache-control"] == "no-cache"
    assert response.text.count(": ping\n\n") >= 2 and response.text.count("event: message\n") == 1
    assert _data_messages(response.text)[-1] == RESULT
    assert "中文" in response.text


async def test_plain_clients_wait_for_json_however_long_it_takes():
    response = await _post(_app(_work_taking(0.15), heartbeat=0.05, stream=False))
    assert response.headers["content-type"].startswith("application/json") and response.json() == RESULT


async def test_progress_notifications_follow_each_ping_when_a_token_was_sent():
    response = await _post(_app(_work_taking(0.18), heartbeat=0.05, stream=True, progress_token="tok-1"))
    progress = [m for m in _data_messages(response.text) if "method" in m]
    assert len(progress) >= 2
    assert len(progress) == response.text.count(": ping\n\n")
    assert all(p["method"] == "notifications/progress" and p["params"]["progressToken"] == "tok-1" for p in progress)
    assert all(isinstance(p["params"]["progress"], int) for p in progress)
    assert _data_messages(response.text)[-1] == RESULT


async def test_no_progress_notifications_without_a_token():
    response = await _post(_app(_work_taking(0.18), heartbeat=0.05, stream=True))
    assert [m for m in _data_messages(response.text) if "method" in m] == []


@pytest.mark.parametrize("meta", [{"progressToken": {"a": 1}}, {"progressToken": True}, {"progressToken": None}, {}, "x"])
def test_only_string_and_integer_progress_tokens_are_used(meta):
    assert read_progress_token({"_meta": meta}) is None


def test_progress_token_accepts_strings_and_integers():
    assert read_progress_token({"_meta": {"progressToken": "t"}}) == "t"
    assert read_progress_token({"_meta": {"progressToken": 5}}) == 5
    assert read_progress_token(None) is None


async def test_work_finishing_at_the_heartbeat_boundary_is_delivered_exactly_once():
    app = _app(_work_taking(0.03), heartbeat=0.03, stream=True)
    for _ in range(30):
        started = time.monotonic()
        response = await asyncio.wait_for(_post(app), timeout=1)
        assert time.monotonic() - started < 1
        if response.headers["content-type"].startswith("application/json"):
            assert response.json() == RESULT
        else:
            finals = [m for m in _data_messages(response.text) if "method" not in m]
            assert finals == [RESULT]
            assert response.text.count("event: message\n") == 1


async def test_disconnect_before_the_response_cancels_the_work():
    cancelled = asyncio.Event()
    app = _app(_cancellable_work(cancelled), heartbeat=0.03, stream=False)
    started = time.monotonic()
    messages = await asyncio.wait_for(_asgi_call(app, disconnect_after=0.05), timeout=2)
    elapsed = time.monotonic() - started
    assert cancelled.is_set() and elapsed < 0.5
    assert messages[0]["type"] == "http.response.start" and messages[0]["status"] == 499


async def test_disconnect_during_the_stream_cancels_the_work():
    cancelled = asyncio.Event()
    app = _app(_cancellable_work(cancelled), heartbeat=0.03, stream=True)
    messages = await asyncio.wait_for(_asgi_call(app, disconnect_after=0.1), timeout=2)
    assert cancelled.is_set()
    start = messages[0]
    assert start["status"] == 200
    assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    assert b": ping\n\n" in body and b"event: message" not in body


async def test_work_error_after_the_stream_started_is_a_jsonrpc_error():
    async def work():
        await asyncio.sleep(0.08)
        raise RuntimeError("boom")

    response = await _post(_app(work, heartbeat=0.03, stream=True))
    assert response.headers["content-type"].startswith("text/event-stream")
    assert _data_messages(response.text)[-1] == {
        "jsonrpc": "2.0", "id": 7, "error": {"code": -32603, "message": "Internal error"},
    }


async def test_work_error_before_the_stream_started_propagates():
    async def work():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _post(_app(work, heartbeat=0.2, stream=True))

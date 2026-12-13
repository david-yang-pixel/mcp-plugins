"""Deliver one tool call's JSON-RPC response: cancel on disconnect, stream long calls.

The public route in front of this service cuts a response that sends no bytes for
60 seconds. Callers that accept an event stream get heartbeats while a long call
runs; plain JSON callers get the response when it is ready (their budget is shorter).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

# Not an official HTTP status; nginx uses it for "client closed request".
CLIENT_CLOSED_REQUEST = 499
PING = ": ping\n\n"


def accepts_event_stream(request: Request) -> bool:
    return "text/event-stream" in request.headers.get("accept", "").lower()


def read_progress_token(params: Any) -> str | int | None:
    meta = params.get("_meta") if isinstance(params, dict) else None
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    if isinstance(token, str) or (isinstance(token, int) and not isinstance(token, bool)):
        return token
    return None


def _event(message: dict[str, Any]) -> str:
    return f"event: message\ndata: {json.dumps(message, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _cancel_and_wait(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _wait_for_disconnect(request: Request) -> None:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


class _WorkStreamResponse(StreamingResponse):
    """A StreamingResponse that cancels the work however the stream ends."""

    def __init__(self, content: AsyncIterator[str], work: asyncio.Task[Any]) -> None:
        super().__init__(
            content,
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._work = work

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _cancel_and_wait(self._work)


async def respond(
    request: Request, work: Callable[[], Awaitable[dict[str, Any]]], *,
    request_id: Any, heartbeat_seconds: float, stream: bool,
    progress_token: str | int | None = None,
) -> Response:
    """Run work() and deliver its JSON-RPC response as JSON or, if it runs long, as an event stream."""
    started = time.monotonic()
    task = asyncio.ensure_future(work())
    watcher = asyncio.ensure_future(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            {task, watcher},
            timeout=heartbeat_seconds if stream else None,
            return_when=asyncio.FIRST_COMPLETED,
        )
        # Stop reading receive() before anything else may read it (StreamingResponse does).
        await _cancel_and_wait(watcher)
    except BaseException:
        await _cancel_and_wait(watcher)
        await _cancel_and_wait(task)
        raise
    if task in done:
        return JSONResponse(task.result())
    if watcher.done() and not watcher.cancelled() and watcher.exception() is None:
        # The caller went away (possibly while the watcher was being stopped).
        await _cancel_and_wait(task)
        return Response(status_code=CLIENT_CLOSED_REQUEST)

    async def events() -> AsyncIterator[str]:
        try:
            while True:
                yield PING
                if progress_token is not None:
                    yield _event({
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {"progressToken": progress_token, "progress": int(time.monotonic() - started)},
                    })
                finished, _ = await asyncio.wait({task}, timeout=heartbeat_seconds)
                if finished:
                    break
            try:
                result = task.result()
            except Exception:  # noqa: BLE001 - reported to the caller as a JSON-RPC error
                result = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Internal error"}}
            yield _event(result)
        finally:
            await _cancel_and_wait(task)

    return _WorkStreamResponse(events(), task)

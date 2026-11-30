from __future__ import annotations

import asyncio
import copy
import hmac
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse

from .audit import configure_audit_logging, emit_tool_audit
from .executor import execute_plan
from .settings import Settings, get_settings
from .structured_tools import STRUCTURED_TOOLS, build_structured_plan
from .sz_commands import help_payload, sz_run_description
from .sz_runner import create_http_client, run_sz


@dataclass
class _CacheEntry:
    expires_at: float
    payload: dict[str, Any]


@dataclass
class _InFlight:
    task: asyncio.Task[dict[str, Any]]
    waiters: int = 0


class _QueryRuntime:
    def __init__(self) -> None:
        self.client: httpx.AsyncClient | None = None
        self.limiters: dict[int, asyncio.Semaphore] = {}
        self.cache: dict[tuple[Any, ...], _CacheEntry] = {}
        self.in_flight: dict[tuple[Any, ...], _InFlight] = {}

    def _prune_cache(self, now: float, max_entries: int) -> None:
        for key, entry in list(self.cache.items()):
            if entry.expires_at <= now:
                del self.cache[key]
        while len(self.cache) >= max_entries:
            oldest = min(self.cache, key=lambda key: self.cache[key].expires_at)
            del self.cache[oldest]

    async def _run_limited(
        self, args: Any, settings: Settings, deadline: float | None,
    ) -> dict[str, Any]:
        limit = max(1, settings.max_concurrent_runs)
        if limit not in self.limiters:
            self.limiters[limit] = asyncio.Semaphore(limit)
        async with self.limiters[limit]:
            timeout = settings.timeout_seconds
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    return {"success": False, "code": "SZ_TOTAL_TIMEOUT", "error": "No time left to query SigNoz"}
            payload = await run_sz(args, settings, client=self.client, timeout=timeout)
            if (
                payload.get("code") == "SZ_TIMEOUT" and timeout < settings.timeout_seconds
                and deadline is not None and time.monotonic() >= deadline
            ):
                # Another waiter on this flight may still have budget to retry.
                return {**payload, "code": "SZ_TOTAL_TIMEOUT", "retryable": True}
            return payload

    async def run(
        self, args: Any, settings: Settings, *,
        remaining: float | None = None, historical: bool = False,
    ) -> dict[str, Any]:
        deadline = None if remaining is None else time.monotonic() + remaining
        args_key = _args_key(args)
        if args_key is None or (remaining is not None and not historical):
            return await self._run_limited(args, settings, deadline)

        ttl = settings.history_cache_ttl_seconds if historical else _cache_ttl(args_key, settings)
        key = (settings.signoz_url, settings.signoz_api_key, historical, *args_key)
        entry = self.cache.get(key)
        if ttl > 0 and entry and entry.expires_at > time.monotonic():
            return copy.deepcopy(entry.payload)

        async def query() -> dict[str, Any]:
            payload = await self._run_limited(args, settings, deadline)
            if ttl > 0 and settings.cache_max_entries > 0 and payload.get("success"):
                now = time.monotonic()
                self._prune_cache(now, settings.cache_max_entries)
                self.cache[key] = _CacheEntry(now + ttl, payload)
            return payload

        if not settings.singleflight_enabled:
            return copy.deepcopy(await query())

        flight = self.in_flight.get(key)
        if flight is None:
            flight = _InFlight(asyncio.create_task(query()))
            self.in_flight[key] = flight
        flight.waiters += 1
        try:
            return copy.deepcopy(await asyncio.shield(flight.task))
        finally:
            flight.waiters -= 1
            if flight.waiters == 0:
                del self.in_flight[key]
                if not flight.task.done():
                    flight.task.cancel()
                    await asyncio.gather(flight.task, return_exceptions=True)


def _check_auth(
    authorization: Optional[str],
    settings: Settings,
) -> None:
    if not settings.api_key:
        raise HTTPException(status_code=503, detail="SIGNOZ_MCP_API_KEY is not configured")
    expected = f"Bearer {settings.api_key}"
    if not hmac.compare_digest((authorization or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _tool_result(
    request_id: Any,
    payload: dict[str, Any],
) -> dict[str, Any]:
    ok = bool(payload.get("success"))
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False),
                },
            ],
            "structuredContent": payload,
            "isError": not ok,
        },
    }


KNOWN_TOOLS: frozenset[str] = frozenset({"sz_run", *(tool["name"] for tool in STRUCTURED_TOOLS)})


# Every tool only queries SigNoz. Clients such as OpenConnector derive read/write
# from these hints; without them unfamiliar tool names are treated as writes.
READ_ONLY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


def _tools_list(request_id: Any) -> dict[str, Any]:
    tools = [
        {
            "name": "sz_run",
            "description": sz_run_description(),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Arguments passed to sz, excluding --json and -q, e.g. "
                            '["query", "SELECT ... WHERE timestamp >= {start_ns}", "--hours", "3"] '
                            'or ["help"].'
                        ),
                    },
                },
                "required": ["args"],
            },
        },
        *STRUCTURED_TOOLS,
    ]
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "tools": [{**tool, "annotations": dict(READ_ONLY_ANNOTATIONS)} for tool in tools],
        },
    }


def _args_key(args: Any) -> tuple[str, ...] | None:
    if not isinstance(args, list) or not args:
        return None
    key: list[str] = []
    for arg in args:
        if not isinstance(arg, str) or "\x00" in arg:
            return None
        key.append(arg)
    return tuple(key)


def _cache_ttl(args_key: tuple[str, ...], settings: Settings) -> float:
    if not args_key:
        return 0.0
    if args_key[0] not in settings.cacheable_command_set:
        return 0.0
    return max(0.0, float(settings.cache_ttl_seconds or 0.0))


def _response_text(response: dict[str, Any] | None) -> str | None:
    try:
        return response["result"]["content"][0]["text"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return None


def _jsonrpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def create_app() -> FastAPI:
    configure_audit_logging()
    runtime = _QueryRuntime()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with create_http_client(max(1, get_settings().max_concurrent_runs)) as client:
            runtime.client = client
            try:
                yield
            finally:
                runtime.client = None
                runtime.cache.clear()
                runtime.limiters.clear()

    app = FastAPI(title="SigNoz MCP", version="0.2.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/sse")
    @app.get("/mcp")
    async def sse(
        authorization: Optional[str] = Header(default=None),
        x_mcp_endpoint: Optional[str] = Header(default=None),
        settings: Settings = Depends(get_settings),
    ) -> StreamingResponse:
        _check_auth(authorization, settings)
        endpoint = x_mcp_endpoint or "/signoz-mcp/mcp"
        if "\r" in endpoint or "\n" in endpoint:
            raise HTTPException(status_code=400, detail="Invalid X-MCP-Endpoint")

        async def event_generator():
            yield f"event: endpoint\ndata: {endpoint}\n\n"
            try:
                while True:
                    await asyncio.sleep(15)
                    yield ": ping\n\n"
            except (asyncio.CancelledError, ConnectionResetError):
                pass

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/mcp", response_model=None)
    async def mcp(
        request: Request,
        authorization: Optional[str] = Header(default=None),
        settings: Settings = Depends(get_settings),
    ) -> Any:
        _check_auth(authorization, settings)
        try:
            body = await request.json()
        except ValueError:
            return _jsonrpc_error(None, -32700, "Parse error")
        if not isinstance(body, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request")
        method = body.get("method")
        request_id = body.get("id")

        # MCP clients send notifications during startup. Notifications have no
        # request id, so they must not return JSON-RPC errors or HTTP 400.
        if request_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return Response(status_code=202)

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "signoz-mcp", "version": "0.2.0"},
                },
            }
        if method == "tools/list":
            return _tools_list(request_id)
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method != "tools/call":
            return _jsonrpc_error(request_id, -32601, f"unsupported method: {method}")

        params = body.get("params", {})
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "Invalid params")
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        started = time.monotonic()
        payload: dict[str, Any] | None = None
        response: dict[str, Any] | None = None
        failure: BaseException | None = None
        try:
            try:
                if not isinstance(arguments, dict):
                    raise ValueError("arguments must be an object")
                if tool_name == "sz_run":
                    args = arguments.get("args")
                    payload = help_payload(args)
                    if payload is None:
                        payload = await runtime.run(args, settings)
                else:
                    plan = build_structured_plan(str(tool_name or ""), arguments, settings=settings)
                    payload = await execute_plan(
                        plan,
                        settings,
                        run_single=runtime.run,
                        run_chunk=runtime.run,
                    )
            except ValueError as e:
                payload = {"success": False, "code": "BAD_ARGUMENTS", "error": str(e)}
            payload.pop("retryable", None)
            response = _tool_result(request_id, payload)
            return response
        except BaseException as exc:
            failure = exc
            raise
        finally:
            emit_tool_audit(
                tool=tool_name if isinstance(tool_name, str) else "",
                known_tools=KNOWN_TOOLS,
                arguments=arguments,
                started=started,
                payload=payload,
                response_text=_response_text(response),
                exception=failure,
            )

    return app


app = create_app()


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "signoz_mcp.app:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )

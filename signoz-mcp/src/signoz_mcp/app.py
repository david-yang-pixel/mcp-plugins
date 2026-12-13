from __future__ import annotations

import asyncio
import copy
import hmac
import json
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from .audit import configure_audit_logging, emit_tool_audit
from .deadline import Deadline, retry_once
from .executor import execute_plan
from .http_client import RebuildingClient
from .scheduler import QueryScheduler
from .settings import Settings, get_settings
from .structured_tools import STRUCTURED_TOOLS, build_structured_plan
from .sz_commands import help_payload, sz_run_description
from .sz_runner import create_http_client, probe_sig_noz, run_sz
from .transport import accepts_event_stream, read_progress_token, respond
from .upstream import Prober, UpstreamState


QueryKind = Literal["raw", "tool", "piece"]

_CACHE_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _encode_cache_payload(payload: dict[str, Any], limit: int) -> bytes | None:
    # Stop at the budget instead of serializing the entire oversized result.
    encoded = bytearray()
    try:
        for chunk in _CACHE_ENCODER.iterencode(payload):
            remaining = limit - len(encoded)
            if len(chunk) > remaining:
                return None
            data = chunk.encode("utf-8")
            if len(data) > remaining:
                return None
            encoded.extend(data)
    except (TypeError, ValueError, RecursionError):
        return None
    return bytes(encoded)


@dataclass
class _CacheEntry:
    expires_at: float
    payload: bytes


@dataclass
class _InFlight:
    task: asyncio.Task[dict[str, Any]]
    waiters: int = 0


class _QueryRuntime:
    def __init__(self) -> None:
        self.client: RebuildingClient | None = None
        self.state = UpstreamState()
        self.prober: Prober | None = None
        self.schedulers: dict[tuple[int, int], QueryScheduler] = {}
        self.cache: OrderedDict[tuple[Any, ...], _CacheEntry] = OrderedDict()
        self.cache_bytes = 0
        self.in_flight: dict[tuple[Any, ...], _InFlight] = {}

    def scheduler_for(self, settings: Settings) -> QueryScheduler:
        key = (max(1, settings.max_concurrent_runs), settings.queue_limit)
        scheduler = self.schedulers.get(key)
        if scheduler is None:
            scheduler = QueryScheduler(max_running=key[0], queue_limit=key[1], state=self.state)
            self.schedulers[key] = scheduler
        return scheduler

    def clear_cache(self) -> None:
        self.cache.clear()
        self.cache_bytes = 0

    def _remove_cache_entry(self, key: tuple[Any, ...]) -> None:
        entry = self.cache.pop(key)
        self.cache_bytes -= len(entry.payload)

    def _store_cache_entry(
        self, key: tuple[Any, ...], payload: bytes, ttl: float, settings: Settings,
    ) -> None:
        now = time.monotonic()
        if key in self.cache:
            self._remove_cache_entry(key)
        for old_key, entry in list(self.cache.items()):
            if entry.expires_at <= now:
                self._remove_cache_entry(old_key)
        while (
            len(self.cache) >= settings.cache_max_entries
            or self.cache_bytes + len(payload) > settings.cache_max_total_bytes
        ):
            self._remove_cache_entry(next(iter(self.cache)))
        self.cache[key] = _CacheEntry(now + ttl, payload)
        self.cache_bytes += len(payload)

    async def _run_scheduled(
        self, args: Any, settings: Settings, deadline: Deadline, kind: QueryKind,
    ) -> dict[str, Any]:
        async def job(timeout: float) -> dict[str, Any]:
            return await run_sz(
                args, settings, client=self.client, timeout=timeout, state=self.state,
                generated=kind != "raw",
            )

        payload = await self.scheduler_for(settings).run(
            job, deadline, query_timeout=settings.timeout_seconds,
        )
        if kind == "piece" and payload.get("code") == "SZ_TIMEOUT" and deadline.expired:
            # Another waiter on this flight may still have budget to retry.
            return {**payload, "code": "SZ_TOTAL_TIMEOUT", "retryable": True}
        return payload

    async def run(
        self, args: Any, settings: Settings, *,
        deadline: Deadline | None = None, historical: bool = False,
        kind: QueryKind = "raw",
    ) -> dict[str, Any]:
        if deadline is None:
            deadline = Deadline(settings.total_timeout_seconds)
        if kind == "piece":
            # The chunk executor applies the retry rule to each piece itself.
            return await self._run_cached(args, settings, deadline, historical, kind)
        call_deadline = deadline  # Narrowed for the closure.
        return await retry_once(
            lambda: self._run_cached(args, settings, call_deadline, historical, kind), call_deadline,
        )

    async def _run_cached(
        self, args: Any, settings: Settings, deadline: Deadline, historical: bool, kind: QueryKind,
    ) -> dict[str, Any]:
        args_key = _args_key(args)
        if args_key is None or (kind == "piece" and not historical):
            return await self._run_scheduled(args, settings, deadline, kind)

        ttl = settings.history_cache_ttl_seconds if historical else _cache_ttl(args_key, settings)
        key = (settings.signoz_url, settings.signoz_api_key, historical, *args_key)
        entry_limit = min(settings.cache_max_entry_bytes, settings.cache_max_total_bytes)
        cache_enabled = ttl > 0 and settings.cache_max_entries > 0 and entry_limit > 0
        if cache_enabled and (entry := self.cache.get(key)) is not None:
            if entry.expires_at > time.monotonic():
                self.cache.move_to_end(key)
                return json.loads(entry.payload)
            self._remove_cache_entry(key)

        async def query() -> dict[str, Any]:
            payload = await self._run_scheduled(args, settings, deadline, kind)
            if cache_enabled and payload.get("success"):
                encoded = _encode_cache_payload(payload, entry_limit)
                if encoded is not None:
                    self._store_cache_entry(key, encoded, ttl, settings)
            return payload

        if not settings.singleflight_enabled:
            return copy.deepcopy(await query())

        flight = self.in_flight.get(key)
        joined = flight is not None
        if flight is None:
            flight = _InFlight(asyncio.create_task(query()))
            self.in_flight[key] = flight
        flight.waiters += 1
        try:
            if not joined:
                # The flight already runs under this caller's deadline.
                return copy.deepcopy(await asyncio.shield(flight.task))
            # A joiner may have a shorter budget than the flight's creator.
            try:
                payload = await asyncio.wait_for(asyncio.shield(flight.task), timeout=deadline.remaining)
            except TimeoutError:
                return _deadline_payload(deadline, kind)
            return copy.deepcopy(payload)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0:
                del self.in_flight[key]
                if not flight.task.done():
                    flight.task.cancel()
                    await asyncio.gather(flight.task, return_exceptions=True)


def _deadline_payload(deadline: Deadline, kind: QueryKind) -> dict[str, Any]:
    if kind == "piece":
        return {"success": False, "code": "SZ_TOTAL_TIMEOUT", "error": "No time left to query SigNoz"}
    return {"success": False, "code": "SZ_TIMEOUT", "error": f"sz timed out after {deadline.seconds:g}s"}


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
        settings = get_settings()
        runtime.state = UpstreamState(breaker_failures=settings.breaker_failures)
        # Schedulers subscribe to the state they were built with.
        runtime.schedulers.clear()
        # Queries are capped at max_concurrent_runs by the scheduler; the extra
        # connection keeps the background probe from queueing behind busy queries.
        pool_size = max(1, settings.max_concurrent_runs) + 1
        client = RebuildingClient(
            lambda: create_http_client(pool_size),
            reset_after_failures=settings.client_reset_after_failures,
        )
        runtime.prober = None
        if settings.signoz_api_key.strip():
            runtime.prober = Prober(
                lambda: probe_sig_noz(settings, client=client, state=runtime.state),
                runtime.state,
                interval=settings.probe_interval_seconds,
                retry_interval=settings.probe_retry_seconds,
            )
        async with client:
            runtime.client = client
            if runtime.prober is not None:
                runtime.prober.start()
            try:
                yield
            finally:
                # Stop probing before the client closes under it.
                if runtime.prober is not None:
                    await runtime.prober.stop()
                runtime.client = None
                runtime.clear_cache()
                runtime.schedulers.clear()

    app = FastAPI(title="SigNoz MCP", version="0.2.0", lifespan=lifespan)
    app.state.runtime = runtime

    def runtime_status(settings: Settings) -> dict[str, Any]:
        snapshot = runtime.state.snapshot()
        scheduler = runtime.scheduler_for(settings)
        return {
            "signoz": snapshot["signoz"] if settings.signoz_api_key.strip() else "unconfigured",
            "breaker": snapshot["breaker"],
            "running": scheduler.running,
            "queued": scheduler.queued,
            "client_rebuilds": runtime.client.rebuilds if runtime.client is not None else 0,
        }

    @app.get("/health")
    async def health(settings: Settings = Depends(get_settings)) -> JSONResponse:
        # Liveness for the deployer's container health check: reports only faults a
        # restart can fix and never waits on SigNoz (that is /ready's job).
        if runtime.client is None:
            return JSONResponse(
                {"ok": False, "code": "NO_CLIENT", "error": "HTTP client is not running"},
                status_code=503,
            )
        if runtime.prober is not None and runtime.prober.stopped_unexpectedly:
            return JSONResponse(
                {"ok": False, "code": "PROBE_STOPPED", "error": "SigNoz probe loop stopped"},
                status_code=503,
            )
        return JSONResponse({"ok": True, **runtime_status(settings)})

    @app.get("/ready")
    async def ready(settings: Settings = Depends(get_settings)) -> JSONResponse:
        # Readiness from the background probe's last result; never queries SigNoz itself.
        status = {**runtime_status(settings), "probe": runtime.state.snapshot()["probe"]}
        if not settings.signoz_api_key.strip():
            return JSONResponse(
                {"ok": False, "code": "NOT_CONFIGURED", "error": "SIGNOZ_API_KEY is not configured", **status},
                status_code=503,
            )
        probe = status["probe"]
        if probe is None:
            return JSONResponse(
                {"ok": False, "code": "STARTING", "error": "no SigNoz probe has completed yet", **status},
                status_code=503,
            )
        if runtime.state.ready:
            return JSONResponse({"ok": True, **status})
        return JSONResponse(
            {"ok": False, "code": probe["code"], "error": probe["error"], **status},
            status_code=503,
        )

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
        stream = accepts_event_stream(request)
        deadline = Deadline(
            settings.total_timeout_seconds if stream else settings.plain_total_timeout_seconds,
        )

        async def call_tool() -> dict[str, Any]:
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
                            payload = await runtime.run(args, settings, deadline=deadline)
                    else:
                        plan = build_structured_plan(str(tool_name or ""), arguments, settings=settings)
                        payload = await execute_plan(
                            plan, settings, deadline=deadline,
                            run_single=lambda a, s: runtime.run(a, s, deadline=deadline, kind="tool"),
                            run_chunk=lambda a, s, *, remaining, historical: runtime.run(
                                a, s, deadline=deadline, historical=historical, kind="piece"),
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
                    queue_ms=int(deadline.queue_seconds * 1000),
                )

        return await respond(
            request, call_tool, request_id=request_id,
            heartbeat_seconds=settings.heartbeat_seconds, stream=stream,
            progress_token=read_progress_token(params),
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

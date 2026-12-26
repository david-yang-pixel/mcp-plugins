from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Optional
from urllib.parse import quote

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .client import _oauth_provider
from .mcp_schema import TOOL_NAMES, enabled_tool_schemas
from .oauth import OAuthError
from .settings import Settings, get_settings
from .tools import handle_tool_call


logger = logging.getLogger("zendesk_mcp")
# Inherit Uvicorn's INFO handler without enabling unrelated application logs.
tool_logger = logging.getLogger("uvicorn.error.zendesk_mcp")


def _check_auth(
    authorization: Optional[str],
    x_api_key: Optional[str],
    settings: Settings,
) -> None:
    if not settings.api_key:
        raise HTTPException(status_code=503, detail="ZENDESK_MCP_API_KEY is not configured")
    if authorization is None:
        supplied_key = x_api_key
    else:
        scheme, _, token = authorization.partition(" ")
        supplied_key = token if scheme.lower() == "bearer" else None
    if supplied_key is not None and secrets.compare_digest(supplied_key.encode(), settings.api_key.encode()):
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


def _attachment_block(data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("encoding") != "base64":
        return None
    encoded = data.get("data_base64")
    if not isinstance(encoded, str):
        return None
    mime_type = str(data.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
    if mime_type.startswith("image/"):
        return {"type": "image", "data": encoded, "mimeType": mime_type}
    if mime_type.startswith("audio/"):
        return {"type": "audio", "data": encoded, "mimeType": mime_type}
    file_name = str(data.get("file_name") or "attachment")
    return {
        "type": "resource",
        "resource": {
            "uri": f"zendesk-attachment:///{quote(file_name, safe='')}",
            "mimeType": mime_type,
            "blob": encoded,
        },
    }


def _attachment_content(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not payload.get("success"):
        return []
    attachment_files = payload.get("_attachment_files") or []
    return [block for item in attachment_files if (block := _attachment_block(item)) is not None]


def _tool_result(request_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
    ok = bool(payload.get("success"))
    public_payload = {key: value for key, value in payload.items() if not key.startswith("_")}
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": json.dumps(public_payload, ensure_ascii=False),
        }
    ]
    content.extend(_attachment_content(payload))
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": content,
            "structuredContent": public_payload,
            "isError": not ok,
        },
    }


def _call_tool_response(
    request_id: Any, name: str, arguments: dict[str, Any], settings: Settings, started: float,
) -> JSONResponse:
    # Tool results already contain JSON values. Render in the same worker as
    # the upstream call, avoiding a second FastAPI walk on the event loop.
    success = False
    try:
        payload = handle_tool_call(name, arguments, settings=settings)
        response = JSONResponse(_tool_result(request_id, payload))
        success = bool(payload.get("success"))
        return response
    finally:
        tool_logger.info(
            "tool_call name=%s success=%s elapsed=%.3f", name, success, time.perf_counter() - started,
        )


def _tools_list(request_id: Any, settings: Settings) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"tools": enabled_tool_schemas(settings.disabled_tool_set)},
    }


def _jsonrpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


# Keepalive checks run this often; tokens rotate only when older than the keepalive age.
KEEPALIVE_INTERVAL_SECONDS = 3600.0
KEEPALIVE_FIRST_DELAY_SECONDS = 10.0


def _oauth_keepalive_loop(settings: Settings, stop: threading.Event) -> None:
    """Rotate idle OAuth tokens so the refresh token never expires unused."""
    max_age = settings.zendesk_oauth_keepalive_hours * 3600.0
    delay = KEEPALIVE_FIRST_DELAY_SECONDS
    while not stop.wait(delay):
        delay = KEEPALIVE_INTERVAL_SECONDS
        try:
            if _oauth_provider(settings).keepalive(max_age):
                logger.info("zendesk_oauth_keepalive refreshed=true")
        except OAuthError as exc:
            logger.warning("zendesk_oauth_keepalive failed: %s", exc)
        except Exception:
            logger.warning("zendesk_oauth_keepalive failed unexpectedly")


@asynccontextmanager
async def _lifespan(_: FastAPI):
    settings = get_settings()
    stop = threading.Event()
    if (
        settings.uses_oauth
        and settings.zendesk_subdomain
        and settings.zendesk_oauth_file
        and settings.zendesk_oauth_keepalive_hours > 0
    ):
        threading.Thread(
            target=_oauth_keepalive_loop,
            args=(settings, stop),
            name="zendesk-oauth-keepalive",
            daemon=True,
        ).start()
    try:
        yield
    finally:
        stop.set()


def _zendesk_auth_health(settings: Settings) -> dict[str, Any]:
    if not settings.uses_oauth:
        return {
            "zendesk_auth_mode": settings.zendesk_auth_mode,
            "zendesk_configured": bool(
                settings.zendesk_auth_mode == "api_token"
                and settings.zendesk_subdomain
                and settings.zendesk_email
                and settings.zendesk_api_token
            ),
        }
    if not (settings.zendesk_subdomain and settings.zendesk_oauth_file):
        return {"zendesk_auth_mode": "oauth", "zendesk_configured": False}
    status = _oauth_provider(settings).status()
    return {
        "zendesk_auth_mode": "oauth",
        "zendesk_configured": bool(status.get("authorized")),
        "zendesk_oauth": status,
    }


def create_app() -> FastAPI:
    app = FastAPI(title="Zendesk MCP", version="0.1.0", lifespan=_lifespan)

    @app.get("/health")
    async def health(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
        details = await run_in_threadpool(_zendesk_auth_health, settings)
        return {"ok": True, **details}

    @app.get("/sse")
    @app.get("/mcp")
    async def sse(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
        x_mcp_endpoint: Optional[str] = Header(default=None),
        settings: Settings = Depends(get_settings),
    ) -> StreamingResponse:
        _check_auth(authorization, x_api_key, settings)
        endpoint = x_mcp_endpoint or "/zendesk-mcp/mcp"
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
        x_api_key: Optional[str] = Header(default=None),
        settings: Settings = Depends(get_settings),
    ) -> Any:
        _check_auth(authorization, x_api_key, settings)
        try:
            body = await request.json()
        except Exception:
            return _jsonrpc_error(None, -32700, "invalid JSON")

        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
            return _jsonrpc_error(None, -32600, "invalid request")
        method = body["method"]
        request_id = body.get("id")
        if request_id is not None and (
            type(request_id) not in (str, int, float)
            or (type(request_id) is float and not math.isfinite(request_id))
        ):
            return _jsonrpc_error(None, -32600, "invalid request id")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "params must be an object")
        if request_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return Response(status_code=202)

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "zendesk-mcp", "version": "0.1.0"},
                },
            }
        if method == "tools/list":
            return _tools_list(request_id, settings)
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method != "tools/call":
            return _jsonrpc_error(request_id, -32601, f"unsupported method: {method}")

        name = params.get("name")
        if not isinstance(name, str):
            return _jsonrpc_error(request_id, -32602, "tool name must be a string")
        if name not in TOOL_NAMES or name in settings.disabled_tool_set:
            return _jsonrpc_error(request_id, -32601, f"unknown tool: {name}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _jsonrpc_error(request_id, -32602, "arguments must be an object")
        return await run_in_threadpool(
            _call_tool_response, request_id, name, arguments, settings, time.perf_counter(),
        )

    return app


app = create_app()


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "zendesk_mcp.app:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        workers=settings.workers,
    )

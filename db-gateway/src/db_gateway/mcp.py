"""MCP JSON-RPC handlers for DB Gateway."""
from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from db_gateway.core import execute_gateway_query, execute_schema_lookup
from db_gateway.kube_read import execute_kube_read
from db_gateway.lambda_logs import execute_plugin_lambda_logs
from db_gateway.mcp_schema import tool_enabled, tools_for


MCP_PROTOCOL_VERSION = "2025-06-18"

_LAMBDA_LOGS_ARGS = (
    "function_name", "tenant_id", "plugin_id", "start_time", "end_time", "since_minutes",
    "filter_pattern", "log_stream_names", "limit", "next_token",
    "timezone", "request_id", "exclude_report_lines",
)

def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


async def handle_mcp_message(message: dict[str, Any], *, cfg: Any) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC message.

    Returns None for accepted notifications, which HTTP transport maps to 202.
    """
    req_id = message.get("id")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, -32600, "invalid method")
    if method.startswith("notifications/"):
        if "id" in message or method == "notifications/":
            return _jsonrpc_error(req_id, -32600, "invalid notification")
        return None
    if req_id is None:
        return _jsonrpc_error(req_id, -32600, "requests must have an id")
    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "initialize":
        requested_version = (
            (message.get("params") or {}).get("protocolVersion")
            or MCP_PROTOCOL_VERSION
        )
        return _jsonrpc_result(req_id, {
            "protocolVersion": str(requested_version),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "db-gateway-mcp", "version": "0.1.0"},
        })

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": tools_for(cfg)})

    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _jsonrpc_error(req_id, -32602, "arguments must be an object")
        if name == "db_gateway_query":
            # Unknown arguments (e.g. the retired ticket_id) are ignored.
            data = await execute_gateway_query(
                cfg=cfg,
                database=str(args.get("database") or ""),
                sql=str(args.get("sql") or ""),
                offset=args.get("offset"),
                limit=args.get("limit"),
                output_format=args.get("format") or "csv",
                explain=args.get("explain"),
                count_total=args.get("count_total"),
                max_cell_chars=args.get("max_cell_chars"),
                max_response_bytes=args.get("max_response_bytes"),
                max_age_ms=args.get("max_age_ms"),
            )
            payload = data.to_json()
        elif name == "db_gateway_schema":
            payload = await execute_schema_lookup(
                cfg=cfg,
                database=str(args.get("database") or ""),
                tables=args.get("tables"),
                table_pattern=args.get("table_pattern"),
            )
        elif name == "plugin_lambda_logs" and tool_enabled(cfg, name):
            payload = await execute_plugin_lambda_logs(
                cfg=cfg, **{k: args[k] for k in _LAMBDA_LOGS_ARGS if k in args},
            )
        elif name == "kube_read" and tool_enabled(cfg, name):
            payload = await execute_kube_read(
                cfg=cfg, cluster=args.get("cluster"), args=args.get("args"),
                grep=args.get("grep"), context_lines=args.get("context_lines"),
                max_output_bytes=args.get("max_output_bytes"),
            )
        else:
            return _jsonrpc_error(req_id, -32601, f"unknown tool: {name}")
        return _jsonrpc_result(req_id, {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": not payload.get("success", False),
        })

    return _jsonrpc_error(req_id, -32601, f"unknown method: {method}")


def mcp_sse_response(message: dict[str, Any] | None = None) -> web.Response:
    """Return a tiny SSE response for clients that probe GET /mcp."""
    data = ""
    if message is not None:
        data = f"event: message\ndata: {json.dumps(message, ensure_ascii=False)}\n\n"
    else:
        data = ": db-gateway-mcp ready\n\n"
    return web.Response(
        text=data,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

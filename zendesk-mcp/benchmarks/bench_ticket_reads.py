"""Run offline with python -B benchmarks/bench_ticket_reads.py, optionally setting BASE_SRC."""
import argparse
import asyncio
import hashlib
import io
import json
import math
import os
import socket
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import requests
import uvicorn


SRC = Path(os.environ.get("BASE_SRC", Path(__file__).resolve().parents[1] / "src")).resolve()
if not (SRC / "zendesk_mcp" / "app.py").is_file():
    raise SystemExit(f"Expected a Zendesk MCP source directory, got {SRC}")
sys.path.insert(0, str(SRC))

from zendesk_mcp import app, tools
from zendesk_mcp.settings import Settings
from zendesk_mcp.transport import API_SESSION


SETTINGS = Settings(
    api_key="offline-only", host="127.0.0.1", port=8100, workers=1,
    audit_log="", allowed_custom_field_ids="", request_timeout_seconds=30,
    connect_timeout_seconds=3, read_timeout_seconds=20, max_retries=0,
    cache_ttl_seconds=300, cache_max_entries=256, download_max_bytes=1024,
    zendesk_subdomain="offline", zendesk_email="test@example.invalid", zendesk_api_token="synthetic",
)
TEXT = '工作流 "HTTP Request" 节点超时。\nHow do I configure retries?'
COMMENTS = [
    {"id": i, "author_id": i % 2, "public": True, "plain_body": f"{i}: {TEXT}",
     "html_body": f"<p>{TEXT}</p>", "metadata": {"flags": []}, "attachments": []}
    for i in range(100)
]


def rss_mib():
    # Linux process RSS, including the ASGI client, mock upstream and service.
    line = next(line for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("VmRSS:"))
    return int(line.split()[1]) / 1024


async def measure(client, options, ticket_id, name, **arguments):
    root = f"{SETTINGS.zendesk_base_url}/tickets/{ticket_id}"
    ticket = {"id": ticket_id, "status": "closed", "updated_at": "2025-01-01T00:00:00Z", "description": TEXT}
    upstream = {
        root: json.dumps({"ticket": ticket}).encode(),
        f"{root}/comments": json.dumps({"comments": COMMENTS, "count": len(COMMENTS)}).encode(),
    }
    calls = []

    def request(method, url, **kwargs):
        assert method == "GET" and url in upstream
        calls.append(url)
        time.sleep(options.delay_ms / 1000)
        response = requests.Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response.raw = io.BytesIO(upstream[url])
        return response

    body = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": {"ticket_id": ticket_id, **arguments}},
    }
    before = rss_mib()
    times = []
    with patch.object(API_SESSION, "request", request):
        for i in range(options.repeats + 1):
            start = time.perf_counter()
            response = await client.post("/mcp", json=body)
            times.append(1000 * (time.perf_counter() - start))
            response.raise_for_status()
            if i == 0:
                first_calls = len(calls)
                sample = response.content
                result = response.json()["result"]
                assert not result["isError"] and result["structuredContent"]["success"]
                data = result["structuredContent"]["data"]
                if name == "get_ticket":
                    assert data["ticket"] == ticket
                if name == "get_ticket_comments" or arguments.get("include_comments"):
                    assert len(data["comments"]) == len(COMMENTS)
            assert response.content == sample
    warm = times[1:]
    label = "get_ticket+comments" if arguments.get("include_comments") else name
    print(json.dumps({
        "source": app.__file__, "scenario": label,
        "loopback": options.loopback, "per_get_ms": options.delay_ms, "repeats": options.repeats,
        "first_ms": round(times[0], 3), "repeat_p50_ms": round(statistics.median(warm), 3),
        "repeat_p95_ms": round(sorted(warm)[math.ceil(len(warm) * .95) - 1], 3),
        "first_gets": first_calls, "repeat_gets": len(calls) - first_calls,
        "rss_before_mib": round(before, 2), "rss_after_mib": round(rss_mib(), 2),
        "bytes": len(sample), "sha256": hashlib.sha256(sample).hexdigest(),
    }), flush=True)


def measure_memory():
    """Touch many distinct pages without network, request tracing or retained responses."""
    def page(client, ticket_id, **kwargs):
        return {"comments": COMMENTS, "count": len(COMMENTS)}

    samples = {0: round(rss_mib(), 2)}
    with patch.object(tools.ZendeskClient, "get_ticket_comments", page):
        for ticket_id in range(1, 5001):
            result = tools.handle_tool_call("get_ticket_comments", {"ticket_id": ticket_id}, settings=SETTINGS)
            assert result["success"] and len(result["data"]["comments"]) == 100
            if ticket_id in {100, 1000, 5000}:
                samples[ticket_id] = round(rss_mib(), 2)
    print(json.dumps({"source": app.__file__, "rss_mib_by_unique_ticket_count": samples}))


@contextmanager
def transport(loopback):
    application = app.create_app()
    if not loopback:
        yield {"transport": httpx.ASGITransport(app=application), "base_url": "http://offline.test"}
        return

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        config = uvicorn.Config(application, log_level="warning", lifespan="off")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.02)
            if not server.started:
                raise RuntimeError("Local Uvicorn server did not start")
            yield {"base_url": f"http://127.0.0.1:{listener.getsockname()[1]}"}
        finally:
            server.should_exit = True
            thread.join(5)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay-ms", type=float, default=250)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--loopback", action="store_true", help="measure HTTP through local Uvicorn")
    parser.add_argument("--memory", action="store_true", help="measure RSS over 5000 distinct comment pages only")
    options = parser.parse_args()
    if options.memory:
        measure_memory()
        return
    if options.repeats < 1 or not math.isfinite(options.delay_ms) or options.delay_ms < 0:
        parser.error("require repeats >= 1 and a non-negative finite delay-ms")
    with patch.object(app, "get_settings", lambda: SETTINGS), transport(options.loopback) as params:
        async with httpx.AsyncClient(
            **params, trust_env=False,
            headers={"Authorization": f"Bearer {SETTINGS.api_key}"},
        ) as client:
            # Initialize FastAPI's thread pool without loading any tickets.
            ping = await client.post("/mcp", json={"jsonrpc": "2.0", "method": "ping", "id": 0})
            ping.raise_for_status()
            # Separate ticket IDs prevent one scenario from warming the next.
            await measure(client, options, 1, "get_ticket")
            await measure(client, options, 2, "get_ticket_comments")
            await measure(client, options, 3, "get_ticket", include_comments=True)


if __name__ == "__main__":
    asyncio.run(main())

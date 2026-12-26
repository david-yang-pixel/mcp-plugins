"""Offline HTTP benchmark. Point PYTHONPATH to another revision's src to compare."""
import asyncio
import hashlib
import math
import statistics
import time
from unittest.mock import patch

import httpx

from zendesk_mcp import app, tools
from zendesk_mcp.settings import Settings


COUNT = 100
SETTINGS = Settings(
    api_key="offline-only", host="127.0.0.1", port=8100, workers=1,
    audit_log="", allowed_custom_field_ids="", request_timeout_seconds=30,
    connect_timeout_seconds=3, read_timeout_seconds=20, max_retries=0,
    cache_ttl_seconds=0, cache_max_entries=0, download_max_bytes=1024,
    zendesk_subdomain="", zendesk_email="", zendesk_api_token="",
)
TEXT = '工作流 "HTTP Request" 节点超时。\nHow do I configure retries for the workflow?'
COMMENTS = [
    {
        "id": i, "author_id": i % 2, "public": True, "created_at": "2025-01-01T00:00:00Z",
        "plain_body": f"{i}: {TEXT}", "body": TEXT, "html_body": f"<p>{TEXT}</p>",
        "metadata": {"flags": [], "system": {"client": "test"}},
        "via": {"channel": "web", "source": {"from": {}, "to": {}, "rel": None}},
        "attachments": [],
    }
    for i in range(100)
]
EVENTS = [
    {
        "id": str(i), "created_at": "2025-01-01T00:00:00Z",
        "author": {"id": str(i % 2), "type": "agent" if i % 2 else "end-user"},
        "content": {"type": "text", "text": f"{i}: {TEXT}"},
        "source": {"type": "web", "integration_id": "test"},
    }
    for i in range(100)
]


class OfflineZendesk:
    def __init__(self, settings):
        pass

    def get_ticket(self, ticket_id):
        return {"ticket": {"id": ticket_id, "status": "open", "description": TEXT}}

    def get_ticket_comments(self, ticket_id, *, page=1, per_page=100):
        return {"comments": COMMENTS[:per_page], "count": len(COMMENTS)}

    def get_ticket_conversation_log(self, ticket_id, *, page_size=100, after=None):
        return {"conversation_log": {"events": EVENTS[:page_size], "meta": {"has_more": False}}}


async def measure(client, name, **arguments):
    body = {
        "jsonrpc": "2.0", "method": "tools/call", "id": 1,
        "params": {"name": name, "arguments": {"ticket_id": 1, **arguments}},
    }
    for _ in range(5):
        sample = await client.post("/mcp", json=body)
        sample.raise_for_status()
    result = sample.json()["result"]
    assert not result["isError"] and result["structuredContent"]["success"]
    timings = []
    for _ in range(COUNT):
        start = time.perf_counter()
        response = await client.post("/mcp", json=body)
        timings.append(time.perf_counter() - start)
        assert response.status_code == 200 and response.content == sample.content
    print(
        f"{name} n={COUNT} p50_ms={1000 * statistics.median(timings):.3f} "
        f"p95_ms={1000 * sorted(timings)[math.ceil(0.95 * COUNT) - 1]:.3f} "
        f"req_s={COUNT / sum(timings):.1f} bytes={len(sample.content)} "
        f"sha256={hashlib.sha256(sample.content).hexdigest()}"
    )


async def main():
    print(f"source={app.__file__}")
    with patch.object(app, "get_settings", lambda: SETTINGS), patch.object(tools, "ZendeskClient", OfflineZendesk):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.create_app()), base_url="http://offline.test",
            headers={"Authorization": f"Bearer {SETTINGS.api_key}"},
        ) as client:
            await measure(client, "get_ticket")
            await measure(client, "get_ticket_comments")
            await measure(client, "get_ticket_conversation_log", force_refresh=True)


if __name__ == "__main__":
    asyncio.run(main())

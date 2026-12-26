from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import threading
from copy import deepcopy

import pytest

import httpx
from fastapi.testclient import TestClient

from zendesk_mcp.client import ZendeskApiError


def _app(monkeypatch, tmp_path):
    monkeypatch.setenv("ZENDESK_MCP_API_KEY", "z" * 32)
    monkeypatch.setenv("ZENDESK_SUBDOMAIN", "example")
    monkeypatch.setenv("ZENDESK_EMAIL", "agent@example.com")
    monkeypatch.setenv("ZENDESK_API_TOKEN", "token")
    monkeypatch.setenv("ZENDESK_MCP_AUDIT_LOG", str(tmp_path / "audit.jsonl"))

    from zendesk_mcp.settings import get_settings

    get_settings.cache_clear()
    from zendesk_mcp.read_cache import _CACHE, _CACHE_LOAD_LOCKS

    _CACHE.clear()
    _CACHE_LOAD_LOCKS.clear()
    from zendesk_mcp.app import create_app

    return create_app()


def _client(monkeypatch, tmp_path):
    return TestClient(_app(monkeypatch, tmp_path))


def _mcp(client: TestClient, payload: dict):
    return client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + "z" * 32},
        json=payload,
    )


def _tool_call(client: TestClient, name: str, arguments: dict, request_id="call-1"):
    return _mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def test_mcp_rejects_missing_bearer_token(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 401


def test_nested_tool_response_renders_in_worker_and_preserves_mcp_content(monkeypatch, tmp_path):
    from zendesk_mcp import app

    workers = []
    public = {"success": True, "data": {"events": [{"id": 1, "body": '测试 "reply"\n', "meta": [None, False]}]}}

    def handle(name, arguments, *, settings):
        workers.append(threading.get_ident())
        return {
            **public,
            "_private": "omit",
            "_attachment_files": [
                {"encoding": "base64", "content_type": "image/png", "data_base64": "YWJj"},
            ],
        }

    class ProbeResponse(app.JSONResponse):
        def render(self, content):
            workers.append(threading.get_ident())
            return super().render(content)

    monkeypatch.setattr(app, "handle_tool_call", handle)
    monkeypatch.setattr(app, "JSONResponse", ProbeResponse)
    response = _tool_call(_client(monkeypatch, tmp_path), "get_ticket", {"ticket_id": 1}, request_id=42)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert len(workers) == 2 and workers[0] == workers[1]
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": 42,
        "result": {
            "content": [
                {"type": "text", "text": json.dumps(public, ensure_ascii=False)},
                {"type": "image", "mimeType": "image/png", "data": "YWJj"},
            ],
            "structuredContent": public,
            "isError": False,
        },
    }


def test_timing_logs_only_validated_tool_name_success_and_duration(monkeypatch, tmp_path, caplog):
    from zendesk_mcp import app

    monkeypatch.setenv("ZENDESK_MCP_DISABLED_TOOLS", "list_views")
    client = _client(monkeypatch, tmp_path)

    def handle(name, arguments, *, settings):
        return {"success": name == "get_ticket", "data": "private response"}

    monkeypatch.setattr(app, "handle_tool_call", handle)
    with caplog.at_level(logging.INFO, logger=app.tool_logger.name):
        for name in ("get_ticket", "get_ticket_comments", "list_views", "invalid\nname"):
            _tool_call(client, name, {"secret": "private args"}, request_id="private id")

    messages = [r.getMessage() for r in caplog.records if r.name == app.tool_logger.name]
    assert len(messages) == 2
    assert re.fullmatch(r"tool_call name=get_ticket success=True elapsed=\d+\.\d{3}", messages[0])
    assert re.fullmatch(r"tool_call name=get_ticket_comments success=False elapsed=\d+\.\d{3}", messages[1])


def test_tools_list_exposes_internal_note_but_excludes_customer_visible_reply_tools(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _mcp(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response.status_code == 200
    tool_names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert "update_ticket_status" in tool_names
    assert "update_ticket_metadata" in tool_names
    assert "add_internal_note" in tool_names
    assert "download_attachment" in tool_names
    assert "public_reply" not in tool_names
    assert "add_public_comment" not in tool_names
    assert "add_comment" not in tool_names


def test_slow_tool_call_does_not_block_ping(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)

    def slow_handle_tool_call(name, arguments, *, settings=None):
        time.sleep(0.35)
        return {"success": True, "data": {"tool": name}}

    monkeypatch.setattr("zendesk_mcp.app.handle_tool_call", slow_handle_tool_call)

    async def run_requests():
        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": "Bearer " + "z" * 32}
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            started = time.perf_counter()
            slow_task = asyncio.create_task(
                client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": "slow",
                        "method": "tools/call",
                        "params": {"name": "list_views", "arguments": {}},
                    },
                )
            )
            await asyncio.sleep(0.05)
            ping_response = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": "ping", "method": "ping"},
            )
            ping_elapsed = time.perf_counter() - started
            slow_response = await slow_task
        return ping_response, slow_response, ping_elapsed

    ping_response, slow_response, ping_elapsed = asyncio.run(run_requests())

    assert ping_response.status_code == 200
    assert slow_response.status_code == 200
    assert ping_elapsed < 0.25


def test_list_views_uses_short_lived_cache(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls: list[int] = []

    class FakeZendesk:
        def list_views(self):
            calls.append(1)
            return {"views": [{"id": 1, "title": "Open tickets"}]}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    first = _tool_call(client, "list_views", {}, request_id="views-1")
    second = _tool_call(client, "list_views", {}, request_id="views-2")

    assert first.json()["result"]["isError"] is False
    assert second.json()["result"]["isError"] is False
    assert calls == [1]


def test_get_ticket_with_conversation_log_uses_cache(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls: list[int] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            calls.append(ticket_id)
            return {"events": [{"id": "evt-1"}], "meta": {"has_more": False}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    first = _tool_call(
        client,
        "get_ticket",
        {"ticket_id": 123, "include_conversation_log": True},
        request_id="ticket-1",
    )
    second = _tool_call(
        client,
        "get_ticket",
        {"ticket_id": 123, "include_conversation_log": True},
        request_id="ticket-2",
    )

    assert first.json()["result"]["isError"] is False
    assert second.json()["result"]["isError"] is False
    assert calls == [123]


def test_get_ticket_conversation_log_cache_invalidates_when_ticket_updated_at_changes(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    updated_at = {"value": "u1"}
    calls: list[int] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": updated_at["value"]}}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            calls.append(ticket_id)
            return {
                "events": [{"id": f"evt-{len(calls)}"}],
                "meta": {"has_more": False},
            }

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    first = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123}, request_id="log-1")
    second = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123}, request_id="log-2")
    updated_at["value"] = "u2"
    third = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123}, request_id="log-3")

    assert first.json()["result"]["isError"] is False
    assert second.json()["result"]["isError"] is False
    assert third.json()["result"]["isError"] is False
    assert calls == [123, 123]
    assert first.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-1"}]
    assert second.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-1"}]
    assert third.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-2"}]


def test_get_ticket_conversation_log_force_refresh_bypasses_cache(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls: list[int] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            calls.append(ticket_id)
            return {
                "events": [{"id": f"evt-{len(calls)}"}],
                "meta": {"has_more": False},
            }

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    first = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123}, request_id="log-1")
    second = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123}, request_id="log-2")
    third = _tool_call(
        client,
        "get_ticket_conversation_log",
        {"ticket_id": 123, "force_refresh": True},
        request_id="log-3",
    )

    assert first.json()["result"]["isError"] is False
    assert second.json()["result"]["isError"] is False
    assert third.json()["result"]["isError"] is False
    assert calls == [123, 123]
    assert first.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-1"}]
    assert second.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-1"}]
    assert third.json()["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-2"}]


def test_get_ticket_can_include_comments_and_conversation_log(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_comments(self, ticket_id: int, page: int = 1, per_page: int = 100):
            return {"comments": [{"id": 1, "body": "comment"}]}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            return {"events": [{"id": "evt-1"}], "meta": {"has_more": False}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "get_ticket",
        {"ticket_id": 123, "include_comments": True, "include_conversation_log": True},
    )

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]["data"]
    assert data["ticket"]["id"] == 123
    assert data["comments"] == [{"id": 1, "body": "comment"}]
    assert data["conversation_log"]["events"] == [{"id": "evt-1"}]


def test_read_only_tool_does_not_repeat_client_retries(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls = 0

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ZendeskApiError(0, "Zendesk connection failed", "tickets/123")
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(client, "get_ticket", {"ticket_id": 123})

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["status_code"] == 0
    assert calls == 1


def test_get_ticket_conversation_log_is_explicit_heavy_tool(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls: list[tuple[int, int, str | None]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            calls.append((ticket_id, page_size, after))
            return {"events": [{"id": "evt-1"}], "meta": {"has_more": False}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "get_ticket_conversation_log",
        {"ticket_id": 123, "conversation_page_size": 50, "conversation_after": "cursor-1"},
    )

    body = response.json()
    assert body["result"]["isError"] is False
    assert body["result"]["structuredContent"]["data"]["events"] == [{"id": "evt-1"}]
    assert calls == [(123, 50, "cursor-1")]


def test_list_attachments_includes_conversation_log_by_default(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_comments(self, ticket_id: int, page: int = 1, per_page: int = 100):
            return {
                "comments": [
                    {
                        "id": 1,
                        "attachments": [
                            {"id": 10, "file_name": "comment.txt", "content_url": "https://example.com/a"}
                        ],
                    }
                ]
            }

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            return {
                "events": [
                    {
                        "id": "evt-1",
                        "attachments": [
                            {"id": "att-1", "name": "conversation.png", "url": "https://example.com/c"}
                        ],
                    }
                ]
            }

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(client, "list_attachments", {"ticket_id": 123})

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]["data"]
    assert data["conversation_log_included"] is True
    assert {attachment["source"] for attachment in data["attachments"]} == {
        "comment",
        "conversation_log",
    }


def test_list_attachments_includes_conversation_log_image_content(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_comments(self, ticket_id: int, page: int = 1, per_page: int = 100):
            return {"comments": []}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            return {
                "events": [
                    {
                        "id": "evt-img",
                        "created_at": "2026-07-01T06:17:53Z",
                        "author": {"zen:support:user_id": 456, "display_name": "customer"},
                        "content": {
                            "type": "image",
                            "media_url": "https://example.zendesk.com/sc/attachments/v2/01ABC/screenshot.png",
                            "media_type": "image/png",
                            "media_size": 150687,
                            "alt_text": "screenshot.png",
                            "attachment_id": "01ABC",
                        },
                    }
                ]
            }

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(client, "list_attachments", {"ticket_id": 123})

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]["data"]
    assert data["attachments"] == [
        {
            "source": "conversation_log",
            "event_id": "evt-img",
            "author_id": 456,
            "created_at": "2026-07-01T06:17:53Z",
            "id": "01ABC",
            "file_name": "screenshot.png",
            "content_url": "https://example.zendesk.com/sc/attachments/v2/01ABC/screenshot.png",
            "content_type": "image/png",
            "size": 150687,
        }
    ]


def test_list_attachments_can_skip_conversation_log_explicitly(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def get_ticket_comments(self, ticket_id: int, page: int = 1, per_page: int = 100):
            return {"comments": []}

        def get_ticket_conversation_log(self, ticket_id: int, *, page_size: int = 100, after=None):
            raise AssertionError("conversation log should be skipped when explicitly disabled")

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "list_attachments",
        {"ticket_id": 123, "include_conversation_log": False},
    )

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]["data"]
    assert data["conversation_log_included"] is False
    assert data["attachments"] == []


@pytest.mark.parametrize("include_json", [False, True])
def test_download_attachment_binary_content_and_legacy_json(monkeypatch, tmp_path, include_json):
    client = _client(monkeypatch, tmp_path)
    calls: list[tuple[str, int]] = []

    class FakeZendesk:
        def download_attachment(self, content_url: str, *, max_bytes: int):
            calls.append((content_url, max_bytes))
            return {
                "content": b"PNGDATA",
                "content_type": "image/png",
                "size": 7,
            }

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "download_attachment",
        {
            "content_url": "https://example.zendesk.com/attachments/token/abc/?name=screenshot.png",
            "file_name": "screenshot.png",
            "max_bytes": 1024,
            **({"include_base64_in_json": True} if include_json else {}),
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]["data"]
    assert data == {
        "content_url": "https://example.zendesk.com/attachments/token/abc/?name=screenshot.png",
        "file_name": "screenshot.png",
        "content_type": "image/png",
        "size": 7,
        "encoding": "base64",
        **({"data_base64": "UE5HREFUQQ=="} if include_json else {}),
    }
    text, image = body["result"]["content"]
    assert json.loads(text["text"])["data"] == data
    assert image == {"type": "image", "data": "UE5HREFUQQ==", "mimeType": "image/png"}
    assert response.text.count("UE5HREFUQQ==") == (3 if include_json else 1)
    assert calls == [
        ("https://example.zendesk.com/attachments/token/abc/?name=screenshot.png", 1024)
    ]


def test_download_attachment_rejects_non_zendesk_url(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _tool_call(
        client,
        "download_attachment",
        {"content_url": "https://evil.example.com/attachments/token/abc"},
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "BAD_ATTACHMENT_URL"


def test_status_update_requires_explicit_user_request(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _tool_call(
        client,
        "update_ticket_status",
        {"ticket_id": 123, "status": "pending", "dry_run": False, "confirm": True},
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "EXPLICIT_STATUS_REQUEST_REQUIRED"


def test_status_update_dry_run_does_not_call_zendesk(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    updates: list[tuple[int, dict]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {
                "ticket": {
                    "id": ticket_id,
                    "status": "open",
                    "updated_at": "2026-06-26T08:00:00Z",
                    "tags": ["saas"],
                }
            }

        def update_ticket(self, ticket_id: int, fields: dict):
            updates.append((ticket_id, fields))
            return {"ticket": {"id": ticket_id, **fields}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "update_ticket_status",
        {
            "ticket_id": 123,
            "status": "pending",
            "explicit_user_status_request": "把 123 改成 pending",
            "dry_run": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]
    assert data["dry_run"] is True
    assert data["diff"] == {"status": {"before": "open", "after": "pending"}}
    assert updates == []


def test_solved_status_requires_extra_confirmation(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "status": "pending", "updated_at": "u1"}}

        def update_ticket(self, ticket_id: int, fields: dict):
            raise AssertionError("should not update without confirm_solve")

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "update_ticket_status",
        {
            "ticket_id": 123,
            "status": "solved",
            "explicit_user_status_request": "把 123 改成 solved",
            "dry_run": False,
            "confirm": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "CONFIRM_SOLVE_REQUIRED"


def test_confirmed_status_update_writes_audit_log(monkeypatch, tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    client = _client(monkeypatch, tmp_path)
    updates: list[tuple[int, dict]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "u1"}}

        def update_ticket(self, ticket_id: int, fields: dict):
            updates.append((ticket_id, fields))
            return {"ticket": {"id": ticket_id, "status": fields["status"], "updated_at": "u2"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "update_ticket_status",
        {
            "ticket_id": 123,
            "status": "pending",
            "explicit_user_status_request": "把 123 改成 pending",
            "dry_run": False,
            "confirm": True,
            "actor": "codex-local",
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    assert updates == [(123, {"status": "pending", "safe_update": True, "updated_stamp": "u1"})]
    audit_line = json.loads(audit_path.read_text().strip())
    assert audit_line["action"] == "update_ticket_status"
    assert audit_line["ticket_id"] == 123
    assert audit_line["actor"] == "codex-local"
    assert audit_line["diff"]["status"] == {"before": "open", "after": "pending"}


def test_internal_note_requires_explicit_user_request(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _tool_call(
        client,
        "add_internal_note",
        {"ticket_id": 123, "body": "Investigated from logs.", "dry_run": False, "confirm": True},
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "EXPLICIT_INTERNAL_NOTE_REQUEST_REQUIRED"


def test_internal_note_rejects_public_comment_flag(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _tool_call(
        client,
        "add_internal_note",
        {
            "ticket_id": 123,
            "body": "Investigated from logs.",
            "public": True,
            "explicit_user_internal_note_request": "给 123 加内部备注",
            "dry_run": False,
            "confirm": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "PUBLIC_COMMENT_FORBIDDEN"


def test_internal_note_dry_run_does_not_call_zendesk(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    notes: list[tuple[int, str]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "u1"}}

        def add_internal_note(self, ticket_id: int, body: str):
            notes.append((ticket_id, body))
            return {"ticket": {"id": ticket_id, "updated_at": "u2"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "add_internal_note",
        {
            "ticket_id": 123,
            "body": "Investigated from logs.",
            "explicit_user_internal_note_request": "给 123 加内部备注",
            "dry_run": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    data = body["result"]["structuredContent"]
    assert data["dry_run"] is True
    assert data["body_preview"] == "Investigated from logs."
    assert notes == []


def test_confirmed_internal_note_writes_private_comment_and_audit_log(monkeypatch, tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    client = _client(monkeypatch, tmp_path)
    notes: list[tuple[int, str]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "u1"}}

        def add_internal_note(self, ticket_id: int, body: str):
            notes.append((ticket_id, body))
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "u2"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "add_internal_note",
        {
            "ticket_id": 123,
            "body": "Investigated from logs.",
            "explicit_user_internal_note_request": "给 123 加内部备注",
            "dry_run": False,
            "confirm": True,
            "actor": "codex-local",
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    assert notes == [(123, "Investigated from logs.")]
    audit_line = json.loads(audit_path.read_text().strip())
    assert audit_line["action"] == "add_internal_note"
    assert audit_line["ticket_id"] == 123
    assert audit_line["actor"] == "codex-local"
    assert audit_line["body_preview"] == "Investigated from logs."


def test_metadata_update_rejects_comment_like_payload(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)

    response = _tool_call(
        client,
        "update_ticket_metadata",
        {
            "ticket_id": 123,
            "priority": "high",
            "comment": {"body": "do not expose comments"},
            "explicit_user_metadata_request": "把 123 优先级改成 high",
            "dry_run": False,
            "confirm": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["code"] == "COMMENT_FIELDS_FORBIDDEN"


def test_metadata_update_preserves_other_tags_and_uses_optimistic_lock(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    updates: list[tuple[int, dict]] = []

    class FakeZendesk:
        def get_ticket(self, ticket_id: int):
            return {
                "ticket": {
                    "id": ticket_id,
                    "priority": "normal",
                    "type": "question",
                    "assignee_id": None,
                    "group_id": 1,
                    "tags": ["saas", "keep_existing"],
                    "updated_at": "u1",
                }
            }

        def update_ticket(self, ticket_id: int, fields: dict):
            updates.append((ticket_id, fields))
            return {"ticket": {"id": ticket_id, **fields, "updated_at": "u2"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda settings=None: FakeZendesk())

    response = _tool_call(
        client,
        "update_ticket_metadata",
        {
            "ticket_id": 123,
            "priority": "high",
            "add_tags": ["needs_logs"],
            "remove_tags": ["saas"],
            "explicit_user_metadata_request": "给 123 加 needs_logs，优先级 high",
            "dry_run": False,
            "confirm": True,
        },
    )

    body = response.json()
    assert body["result"]["isError"] is False
    assert updates == [
        (
            123,
            {
                "priority": "high",
                "tags": ["keep_existing", "needs_logs"],
                "safe_update": True,
                "updated_stamp": "u1",
            },
        )
    ]


@pytest.mark.parametrize("mime,filename", [
    ("text/markdown; charset=utf-8", "file"), ("application/json", "file"),
    ("application/xml", "file"), ("application/x-yaml", "file"),
    ("application/octet-stream", "file.LOG"), ("application/octet-stream", "file.csv"),
])
def test_text_attachment_decodes_invalid_utf8_and_reports_truncation(monkeypatch, tmp_path, mime, filename):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def download_attachment(self, content_url, *, max_bytes):
            return {"content": b"a\xffbc", "content_type": mime}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "download_attachment", {
        "content_url": "https://example.zendesk.com/attachments/token/example",
        "file_name": filename, "max_text_chars": 2, "include_base64_in_json": True,
    }).json()["result"]
    assert result["isError"] is False
    assert len(result["content"]) == 1
    data = result["structuredContent"]["data"]
    assert {key: data[key] for key in ("encoding", "text", "truncated", "total_chars")} == {
        "encoding": "utf-8", "text": "a�", "truncated": True, "total_chars": 4,
    }
    assert "data_base64" not in data


@pytest.mark.parametrize("mime,content_type", [("audio/wav", "audio"), ("application/pdf", "resource")])
def test_download_adds_standard_binary_block(monkeypatch, tmp_path, mime, content_type):
    client = _client(monkeypatch, tmp_path)

    class FakeZendesk:
        def download_attachment(self, content_url, *, max_bytes):
            return {"content": b"data", "content_type": mime}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "download_attachment", {
        "content_url": "https://example.zendesk.com/attachments/token/example",
    }).json()["result"]
    block = result["content"][1]
    assert block["type"] == content_type
    data = block.get("resource", block)
    assert data["mimeType"] == mime
    assert data.get("blob", data.get("data")) == "ZGF0YQ=="


def test_ticket_batches_attachments_concurrently_and_stops_at_byte_budget(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    reads = threading.Barrier(2)
    downloads = threading.Barrier(4)
    calls = []
    urls = [f"https://example.zendesk.com/attachments/token/{index}" for index in range(5)]
    attachments = [
        {"id": index, "content_url": url, "file_name": f"file-{index}.{'txt' if index == 0 else 'png'}", "size": 4}
        for index, url in enumerate(urls)
    ]

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            calls.append("ticket")
            return {"ticket": {"id": ticket_id}}

        def get_ticket_comments(self, ticket_id):
            calls.append("comments")
            reads.wait(timeout=2)
            return {"comments": [], "next_page": "synthetic-next-page"}

        def get_ticket_conversation_log(self, ticket_id, *, page_size, after):
            calls.append("conversation")
            reads.wait(timeout=2)
            return {"events": [{"attachments": attachments}]}

        def download_attachment(self, content_url, *, max_bytes):
            calls.append(content_url)
            assert max_bytes == 4
            downloads.wait(timeout=2)
            return {"content": b"data", "content_type": "image/png"}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "get_ticket", {
        "ticket_id": 123, "include_comments": True, "include_conversation_log": True,
        "include_attachment_files": True, "max_total_attachment_bytes": 16,
    }).json()["result"]
    data = result["structuredContent"]["data"]
    assert data["comments"] == [] and data["comments_has_more"]
    assert data["attachment_file_count"] == 4 and data["attachment_file_total"] == 5
    assert [row["content_url"] for row in data["attachment_files"]] == urls[:4]
    assert data["attachment_files"][0]["text"] == "data"
    assert data["attachment_file_errors"][0]["file_name"] == "file-4.png"
    assert "byte budget" in data["attachment_file_errors"][0]["error"]
    assert [block["type"] for block in result["content"]] == ["text", "image", "image", "image"]
    assert sorted(calls) == sorted(["ticket", "comments", "conversation", *urls[:4]])


def test_ticket_empty_comment_and_event_pages_are_fetched_once(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            calls.append("ticket")
            return {"ticket": {"id": ticket_id}}

        def get_ticket_comments(self, ticket_id):
            calls.append("comments")
            return {"comments": []}

        def get_ticket_conversation_log(self, ticket_id, *, page_size, after):
            calls.append("conversation")
            return {"events": []}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "get_ticket", {
        "ticket_id": 123, "include_comments": True, "include_conversation_log": True,
        "include_attachment_files": True,
    }).json()["result"]
    data = result["structuredContent"]["data"]
    assert data["comments"] == [] and not data["comments_has_more"]
    assert data["attachment_file_count"] == 0
    assert sorted(calls) == ["comments", "conversation", "ticket"]


def test_unknown_size_download_receives_remaining_budget_and_stops_on_overflow(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    urls = [f"https://example.zendesk.com/attachments/token/{index}" for index in range(3)]
    calls = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            return {"ticket": {"id": ticket_id}}

        def get_ticket_comments(self, ticket_id):
            return {"comments": [{"attachments": [{"content_url": url} for url in urls]}]}

        def get_ticket_conversation_log(self, *args, **kwargs):
            return {"events": []}

        def download_attachment(self, content_url, *, max_bytes):
            calls.append((content_url, max_bytes))
            if content_url == urls[1]:
                raise ZendeskApiError(413, "Zendesk attachment too large")
            return {"content": b"data"}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "get_ticket", {
        "ticket_id": 123, "include_attachment_files": True, "max_total_attachment_bytes": 6,
    }).json()["result"]["structuredContent"]["data"]
    assert result["attachment_file_count"] == 1
    assert "byte budget" in result["attachment_file_errors"][0]["error"]
    assert calls == [(urls[0], 6), (urls[1], 2)]


def test_conversation_force_refresh_skips_ticket_and_invalidates_cached_pages(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            calls.append("ticket")
            return {"ticket": {"updated_at": "u1"}}

        def get_ticket_conversation_log(self, ticket_id, *, page_size, after):
            calls.append(after)
            return {"conversation_log": {"events": [{
                "id": "event-1", "author": {"type": "end-user"}, "timestamp": "2026-01-01",
            }], "meta": {"has_more": True, "after_cursor": "next"}}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    for args in ({"conversation_after": "next"}, {"force_refresh": True}, {"conversation_after": "next"}):
        result = _tool_call(client, "get_ticket_conversation_log", {"ticket_id": 123, **args}).json()["result"]
        data = result["structuredContent"]["data"]["conversation_log"]
        assert data["events"][0]["author"]["type"] == "end-user"
        assert data["events"][0]["timestamp"] == "2026-01-01"
        assert data["meta"]["after_cursor"] == "next"
    assert calls == ["ticket", "next", None, "ticket", "next"]


def test_parallel_ticket_reads_share_call_deadline(monkeypatch, tmp_path):
    from zendesk_mcp.transport import remaining_time

    monkeypatch.setenv("ZENDESK_MCP_REQUEST_TIMEOUT_SECONDS", "0.2")
    client = _client(monkeypatch, tmp_path)
    read_budget = []
    release = threading.Event()
    tasks_done = [threading.Event(), threading.Event()]
    initial_budget = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            initial_budget.append(remaining_time())
            time.sleep(0.04)
            return {"ticket": {"id": ticket_id}}

        def get_ticket_comments(self, ticket_id):
            read_budget.append(remaining_time())
            release.wait(timeout=2)
            tasks_done[0].set()
            return {"comments": []}

        def get_ticket_conversation_log(self, *args, **kwargs):
            read_budget.append(remaining_time())
            release.wait(timeout=2)
            tasks_done[1].set()
            return {"events": []}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    try:
        result = _tool_call(client, "get_ticket", {
            "ticket_id": 123, "include_comments": True, "include_conversation_log": True,
        }).json()["result"]
        assert result["isError"]
        assert result["structuredContent"]["status_code"] == 0
        assert len(read_budget) == 2
        assert all(0 < budget < initial_budget[0] - 0.03 for budget in read_budget)
    finally:
        release.set()
        for task in tasks_done:
            assert task.wait(timeout=2)


def test_get_ticket_sideloads_compact_context_and_preserves_full_response(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    calls = []
    raw = {
        "ticket": {
            "id": 123, "requester_id": 1, "assignee_id": 2, "organization_id": 3, "group_id": 4,
            "custom_fields": [{"id": 9, "value": None}, {"id": 10, "value": False}], "fields": [{"id": 9}],
        },
        "users": [{"id": 1, "name": "Customer", "notes": "note"}, {"id": 2, "name": "Agent"}],
        "organizations": [{"id": 3, "name": "Org", "details": "details"}],
        "groups": [{"id": 4, "name": "Group"}],
    }

    class FakeZendesk:
        def get_ticket(self, ticket_id, *, include_context=False):
            calls.append(include_context)
            return deepcopy(raw)

        def get_organization(self, organization_id):
            return {"organization": {"id": organization_id, "name": "Org"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    args = {"ticket_id": 123, "include_context": True}
    compact = _tool_call(client, "get_ticket", args).json()["result"]["structuredContent"]["data"]
    full = _tool_call(client, "get_ticket", {**args, "compact": False}).json()["result"]["structuredContent"]["data"]
    assert calls == [True, True]
    assert compact["context"] == {
        "requester": {"id": 1, "name": "Customer"}, "assignee": {"id": 2, "name": "Agent"},
        "organization": {"id": 3, "name": "Org"}, "group": {"id": 4, "name": "Group"},
    }
    assert not {"users", "organizations", "groups"} & compact.keys()
    assert compact["ticket"]["custom_fields"] == [{"id": 10, "value": False}]
    assert "fields" not in compact["ticket"]
    assert full == {**raw, "context": compact["context"]}
    organization = _tool_call(client, "get_organization", {"organization_id": 3}).json()["result"]
    assert organization["structuredContent"]["data"] == {"organization": {"id": 3, "name": "Org"}}


@pytest.mark.parametrize("tool,args,key", [
    ("list_tickets", {}, "tickets"), ("search_tickets", {"query": "error"}, "results"),
    ("get_view_tickets", {"view_id": 8}, "tickets"),
])
def test_ticket_lists_shorten_description_only_in_compact_mode(monkeypatch, tmp_path, tool, args, key):
    client = _client(monkeypatch, tmp_path)
    row = {"id": 123, "description": "x" * 600, "fields": [], "custom_fields": [{"id": 1, "value": None}]}

    class FakeZendesk:
        def list_tickets(self, *args, **kwargs):
            return {key: [deepcopy(row)], "count": 1}

        search_tickets = get_view_tickets = list_tickets

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    compact = _tool_call(client, tool, args).json()["result"]["structuredContent"]["data"]
    full = _tool_call(client, tool, {**args, "compact": False}).json()["result"]["structuredContent"]["data"]
    assert compact == {key: [{"id": 123, "description": "x" * 497 + "...", "custom_fields": []}], "count": 1}
    assert full == {key: [row], "count": 1}


def test_compact_comments_and_conversations_preserve_paging_and_full_cached_data(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    comment = {
        "id": 1, "body": "body", "plain_body": "plain", "html_body": "<p>html</p>",
        "metadata": {"system": {"client": "sample"}, "custom": "keep"},
        "attachments": [{"id": 2, "file_name": "example.txt", "thumbnails": [{"id": 3}]}],
    }
    conversation = {"events": [{"id": "e1", "content": comment}], "meta": {"has_more": True}}
    calls = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            return {"ticket": {"id": ticket_id, "updated_at": "u1"}}

        def get_ticket_comments(self, ticket_id, **kwargs):
            return {"comments": [deepcopy(comment), {"id": 2, "body": "fallback"}], "count": 200}

        def get_ticket_conversation_log(self, *args, **kwargs):
            calls.append(1)
            return deepcopy(conversation)

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    args = {"ticket_id": 123, "include_conversation_log": True}
    compact = _tool_call(client, "get_ticket_comments", args).json()["result"]["structuredContent"]["data"]
    assert compact["comments_has_more"]
    slim = {"id": 1, "plain_body": "plain", "metadata": {"custom": "keep"},
            "attachments": [{"id": 2, "file_name": "example.txt"}]}
    assert compact["comments"] == [slim, {"id": 2, "body": "fallback"}]
    assert compact["conversation_log"] == {"events": [{"id": "e1", "content": slim}], "meta": {"has_more": True}}
    full = _tool_call(client, "get_ticket_conversation_log", {
        "ticket_id": 123, "compact": False,
    }).json()["result"]["structuredContent"]["data"]
    assert full == conversation and calls == [1]


@pytest.mark.parametrize("headers,expected", [
    ({"Authorization": "bEaReR " + "z" * 32}, 200), ({"X-API-Key": "z" * 32}, 200),
    ({"Authorization": "Basic junk", "X-API-Key": "z" * 32}, 401),
    ({"Authorization": "Bearer junk", "X-API-Key": "z" * 32}, 401),
    ({"Authorization": "", "X-API-Key": "z" * 32}, 401),
])
def test_authorization_takes_precedence_over_api_key_header(monkeypatch, tmp_path, headers, expected):
    client = _client(monkeypatch, tmp_path)
    response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response.status_code == expected


@pytest.mark.parametrize("payload,code", [
    ([], -32600), (42, -32600), ({"jsonrpc": "2.0", "method": []}, -32600),
    ({"jsonrpc": "2.0", "id": {}, "method": "ping"}, -32600),
    ({"jsonrpc": "2.0", "method": "tools/call", "params": []}, -32602),
    ({"jsonrpc": "2.0", "method": "ping", "params": None}, -32602),
    ({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": []}}, -32602),
    ({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_ticket", "arguments": []}}, -32602),
])
def test_rpc_rejects_invalid_request_and_param_types(monkeypatch, tmp_path, payload, code):
    response = _mcp(_client(monkeypatch, tmp_path), payload)
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize("newline", ["\r", "\n"])
def test_sse_endpoint_rejects_newlines(monkeypatch, tmp_path, newline):
    response = _client(monkeypatch, tmp_path).get("/sse", headers={
        "Authorization": "Bearer " + "z" * 32, "X-MCP-Endpoint": f"/mcp{newline}event: unwanted",
    })
    assert response.status_code == 400


@pytest.mark.parametrize("tool,args", [
    ("list_tickets", {"page": True}), ("get_ticket_comments", {"ticket_id": 123, "per_page": True}),
    ("download_attachment", {"content_url": "https://example.zendesk.com/attachments/token/abc", "max_text_chars": True}),
])
def test_integer_limits_reject_bool(monkeypatch, tmp_path, tool, args):
    result = _tool_call(_client(monkeypatch, tmp_path), tool, args).json()["result"]
    assert result["structuredContent"]["code"] == "BAD_ARGUMENTS"


def test_audit_failure_preserves_successful_write(monkeypatch, tmp_path, caplog):
    client = _client(monkeypatch, tmp_path)
    (tmp_path / "audit.jsonl").mkdir()
    updates = []

    class FakeZendesk:
        def get_ticket(self, ticket_id):
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "u1"}}

        def update_ticket(self, ticket_id, fields):
            updates.append(fields)
            return {"ticket": {"id": ticket_id, "status": "pending", "updated_at": "u2"}}

    monkeypatch.setattr("zendesk_mcp.tools.ZendeskClient", lambda *args: FakeZendesk())
    result = _tool_call(client, "update_ticket_status", {
        "ticket_id": 123, "status": "pending", "dry_run": False, "confirm": True,
        "explicit_user_status_request": "把 123 改成 pending",
    }).json()["result"]
    assert result["isError"] is False and result["structuredContent"]["audit_id"] is None
    assert updates == [{"status": "pending", "safe_update": True, "updated_stamp": "u1"}]
    assert "Could not write Zendesk audit record" in caplog.text

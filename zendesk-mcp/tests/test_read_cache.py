from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from requests.exceptions import Timeout

from zendesk_mcp import read_cache, tools
from zendesk_mcp.client import ZendeskApiError
from zendesk_mcp.settings import Settings
from zendesk_mcp.transport import request_deadline


@pytest.fixture
def settings(tmp_path):
    read_cache._CACHE.clear()
    return Settings(
        api_key="test", host="127.0.0.1", port=8100, workers=1,
        audit_log=str(tmp_path / "audit"), allowed_custom_field_ids="",
        request_timeout_seconds=30, connect_timeout_seconds=3, read_timeout_seconds=20,
        max_retries=0, cache_ttl_seconds=300, cache_max_entries=256, download_max_bytes=1024,
        zendesk_subdomain="example", zendesk_email="", zendesk_api_token="",
    )


def test_reads_share_raw_pages_and_preserve_response_isolation(settings, monkeypatch):
    calls = []

    class Client:
        def get_ticket(self, ticket_id, *, include_context=False):
            calls.append(("ticket", ticket_id, include_context))
            return {"ticket": {"id": ticket_id, "updated_at": "v1"}}

        def get_ticket_comments(self, ticket_id, *, page=1, per_page=100):
            calls.append(("comments", ticket_id, page, per_page))
            return {"comments": [{"id": page, "plain_body": "text", "html_body": "html"}]}

        def get_ticket_conversation_log(self, *args, **kwargs):
            calls.append("conversation")
            return {"events": [{"id": 1}]}

    monkeypatch.setattr(tools, "ZendeskClient", lambda settings: Client())

    def read(name="get_ticket", **args):
        return tools.handle_tool_call(name, {"ticket_id": 1, **args}, settings=settings)["data"]

    first = read(include_comments=True, include_conversation_log=True)
    assert "html_body" not in first["comments"][0]
    first["comments"][0]["plain_body"] = "modified"
    first["ticket"]["id"] = 0
    assert read()["ticket"]["id"] == 1
    full = read("get_ticket_comments", compact=False, include_conversation_log=True)
    assert full["comments"][0] == {"id": 1, "plain_body": "text", "html_body": "html"}
    assert Counter(calls) == Counter([("ticket", 1, False), ("comments", 1, 1, 100), "conversation"])
    calls.clear()
    read(include_context=True)
    read(include_context=True)
    read("get_ticket_comments", page=2)
    read("get_ticket_comments", per_page=10)
    read(ticket_id=2)
    assert calls == [("ticket", 1, True), ("comments", 1, 2, 100), ("comments", 1, 1, 10), ("ticket", 2, False)]
    calls.clear()
    read("get_ticket_comments", force_refresh=True)
    read(include_comments=True)
    read("get_ticket_comments", page=2)
    read(ticket_id=2)
    assert calls == [("comments", 1, 1, 100), ("ticket", 1, False), ("comments", 1, 2, 100)]


def test_external_version_change_and_denied_preflight(settings, monkeypatch):
    class Client:
        stamp = "v1"

        def get_ticket(self, ticket_id):
            if not self.stamp:
                raise ZendeskApiError(403, "denied")
            return {"ticket": {"id": ticket_id, "updated_at": self.stamp}}

        def get_ticket_comments(self, ticket_id):
            return {"comments": [{"id": self.stamp}]}

        def get_ticket_conversation_log(self, *args, **kwargs):
            return {"events": []}

    client = Client()
    monkeypatch.setattr(tools, "ZendeskClient", lambda settings: client)

    def call(name):
        return tools.handle_tool_call(name, {"ticket_id": 1, "include_comments": True}, settings=settings)

    assert call("get_ticket")["data"]["comments"][0]["id"] == "v1"
    client.stamp = "v2"
    assert call("get_ticket_conversation_log")["success"]
    assert call("get_ticket")["data"]["comments"][0]["id"] == "v2"
    client.stamp = None
    assert call("get_ticket_conversation_log")["status_code"] == 403
    assert call("get_ticket")["status_code"] == 403


def test_ttl_and_errors_never_serve_stale_ticket(settings, monkeypatch):
    now = 0.0
    monkeypatch.setattr(read_cache, "time", SimpleNamespace(monotonic=lambda: now))
    results = iter(["old", None, "new"])

    def load():
        value = next(results)
        if value is None:
            raise ZendeskApiError(503, "busy")
        return {"ticket": {"id": 1, "subject": value}}

    def read():
        return read_cache.cached_read("get_ticket", {}, settings, load, resource_id=1)["ticket"]["subject"]

    assert read() == "old"
    now = 9.9
    assert read() == "old"
    now = 10.0
    with pytest.raises(ZendeskApiError):
        read()
    assert read() == "new"


@pytest.mark.parametrize("overrides", [
    {"ticket_cache_ttl_seconds": 0}, {"cache_max_entries": 0}, {"cache_ttl_seconds": 0}, {"workers": 2},
])
def test_cache_can_be_disabled(settings, overrides):
    for i in range(2):
        result = read_cache.cached_read("get_ticket_comments", {}, replace(settings, **overrides),
                                        lambda: {"comments": [i]}, resource_id=1)
        assert result["comments"] == [i]


def test_byte_bound_count_and_oversize(settings, monkeypatch):
    monkeypatch.setattr(read_cache, "_MAX_ENTRY_BYTES", 100)
    monkeypatch.setattr(read_cache, "_MAX_BYTES", 180)

    def read(ticket_id, size, config=settings):
        return read_cache.cached_read("get_ticket_comments", {}, config,
                                      lambda: {"comments": ["字" * size]}, resource_id=ticket_id)
    for i in range(50):
        read(i, 20)
    assert len(read_cache._CACHE) == 2
    assert sum(len(e.body) for e in read_cache._CACHE.values()) <= 180
    assert read(100, 50)["comments"] == ["字" * 50]
    assert read(100, 60)["comments"] == ["字" * 60]
    read(100, 1, replace(settings, cache_max_entries=1))
    assert len(read_cache._CACHE) == 1


def test_settings_and_oauth_generation_are_isolated(tmp_path, settings):
    path = tmp_path / "oauth"
    path.touch()
    oauth = replace(settings, zendesk_auth_mode="oauth", zendesk_oauth_file=str(path))

    def read(config, value):
        return read_cache.cached_read("get_ticket_comments", {}, config, lambda: {"comments": [value]},
                                      resource_id=1)["comments"]
    assert read(oauth, 1) == read(oauth, 2) == [1]
    assert read(replace(oauth, zendesk_subdomain="other"), 3) == [3]
    replacement = tmp_path / "new"
    replacement.touch()
    replacement.replace(path)
    assert read(oauth, 4) == [4]


def test_identical_reads_coalesce_with_deadlines_and_no_lock_leak(settings):
    entered, release = Event(), Event()
    calls = []

    def load():
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return {"comments": [1]}

    def read():
        return read_cache.cached_read("get_ticket_comments", {}, settings, load, resource_id=1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(read) for _ in range(8)]
        try:
            assert entered.wait(2)
            with request_deadline(0.02), pytest.raises(Timeout):
                read()
        finally:
            release.set()
        assert all(f.result() == {"comments": [1]} for f in futures)
    assert calls == [1]
    assert not read_cache._CACHE_LOAD_LOCKS


def test_invalidation_detaches_inflight_load(settings):
    entered, release = Event(), Event()

    def load():
        entered.set()
        assert release.wait(3)
        return {"comments": ["old"]}

    def read(loader):
        return read_cache.cached_read("get_ticket_comments", {}, settings, loader, resource_id=1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(read, load)
        try:
            assert entered.wait(2)
            read_cache.invalidate(settings, 1)
            assert read(lambda: {"comments": ["new"]})["comments"] == ["new"]
        finally:
            release.set()
        assert old.result()["comments"] == ["old"]
    assert read(lambda: pytest.fail("unexpected miss"))["comments"] == ["new"]


def test_detail_refresh_replaces_all_variants_and_comments(settings, monkeypatch):
    now = 0.0
    monkeypatch.setattr(read_cache, "time", SimpleNamespace(monotonic=lambda: now))
    calls = []

    class Client:
        def get_ticket(self, ticket_id, **kwargs):
            calls.append("ticket")
            return {"ticket": {"id": ticket_id, "updated_at": str(now)}}

        def get_ticket_comments(self, ticket_id):
            calls.append("comments")
            return {"comments": [{"id": now}]}

    monkeypatch.setattr(tools, "ZendeskClient", lambda settings: Client())

    def read(**args):
        return tools.handle_tool_call("get_ticket", {"ticket_id": 1, **args}, settings=settings)["data"]

    read()
    now = 5.0
    read(include_comments=True)
    now = 10.1
    assert read(include_comments=True)["comments"][0]["id"] == now
    read(include_comments=True)
    assert calls == ["ticket", "comments", "ticket", "comments"]
    read(include_context=True)
    read(force_refresh=True)
    calls.clear()
    read(include_comments=True)
    read(include_context=True)
    assert calls == ["comments", "ticket"]


@pytest.mark.parametrize("name,fields", [
    ("update_ticket_status", {"status": "pending", "explicit_user_status_request": "set pending"}),
    ("update_ticket_metadata", {"priority": "urgent", "explicit_user_metadata_request": "set urgent"}),
    ("add_internal_note", {"body": "test", "explicit_user_internal_note_request": "add note"}),
])
@pytest.mark.parametrize("timeout", [False, True])
def test_writes_read_live_and_invalidate_all_ticket_pages(monkeypatch, settings, name, fields, timeout):
    calls = []

    class Client:
        revision = 1

        def get_ticket(self, ticket_id, **kwargs):
            calls.append("read")
            # Same timestamp throughout so a version change cannot mask stale data.
            return {"ticket": {"id": ticket_id, "status": "open", "updated_at": "v1", "subject": str(self.revision)}}

        def get_ticket_comments(self, ticket_id, *, page=1, per_page=100):
            return {"comments": [{"id": self.revision * 10 + page}]}

        def get_ticket_conversation_log(self, ticket_id, *, page_size, after):
            return {"events": [{"id": self.revision}]}

        def update_ticket(self, ticket_id, fields):
            calls.append("put")
            self.revision += 1
            if timeout:
                raise Timeout("response lost after update")
            return {"ticket": {"id": ticket_id, "updated_at": "v1"}}

        add_internal_note = update_ticket

    client = Client()
    monkeypatch.setattr(tools, "ZendeskClient", lambda settings: client)

    def call(tool, **args):
        return tools.handle_tool_call(tool, {"ticket_id": 42, **args}, settings=settings)

    def snapshot():
        ticket = call("get_ticket")["data"]["ticket"]
        comments = [call("get_ticket_comments", page=p)["data"]["comments"][0]["id"] for p in (1, 2)]
        log = call("get_ticket_conversation_log", ticket_updated_at="v1")["data"]
        return ticket["subject"], comments, log["events"][0]["id"]

    assert snapshot() == ("1", [11, 12], 1)
    calls.clear()
    assert call(name, dry_run=True, **fields)["success"]
    assert calls == ["read"]
    result = call(name, dry_run=False, confirm=True, **fields)
    assert calls == ["read", "read", "put"]
    if timeout:
        assert result["code"] == "ZENDESK_API_ERROR"
    else:
        assert result["success"]
    assert snapshot() == ("2", [21, 22], 2)


def test_reauthorization_discards_cached_groups(monkeypatch, settings, tmp_path):
    path = tmp_path / "oauth"
    path.touch()
    settings = replace(settings, zendesk_auth_mode="oauth", zendesk_oauth_file=str(path))
    provider = SimpleNamespace(complete_authorization=lambda callback: {"user_id": 2})
    groups = iter([{"groups": [{"id": 1}]}, {"groups": [{"id": 2}]}])
    monkeypatch.setattr(tools, "_oauth_provider", lambda settings: provider)
    monkeypatch.setattr(tools, "ZendeskClient", lambda settings: SimpleNamespace(list_groups=lambda: next(groups)))

    def group():
        return tools.handle_tool_call("list_groups", {}, settings=settings)["data"]["groups"][0]["id"]

    assert group() == group() == 1
    assert tools.handle_tool_call("zendesk_auth_complete", {"callback_url": "example"}, settings=settings)["success"]
    assert group() == 2

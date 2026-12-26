"""Regression tests for descriptor caching, subprocess output and MCP concurrency."""
import asyncio
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.server.auth.provider import TokenError

from difyctl_mcp import files
from difyctl_mcp.app import LARGE_REQUEST_BYTES, LargeRequestLimit
from difyctl_mcp.login import Login
from difyctl_mcp.oauth import Provider
from difyctl_mcp.runner import Run, Runner
from difyctl_mcp.service import Service, stream_summary
from difyctl_mcp.settings import Settings
from difyctl_mcp.store import SCHEMA, Store


ACCOUNT = "acc"
TOKEN = SimpleNamespace(subject=ACCOUNT, client_id="client", scopes=["difyctl:destructive"])
EMAIL = "test@example.invalid"


@pytest.fixture
def service(tmp_path):
    settings = Settings(data_dir=tmp_path)
    store = Store(settings.database)
    store.adopt_session(ACCOUNT, EMAIL, str(tmp_path / "old"), int(time.time()) + 10 * 86400)
    return Service(settings, store, SimpleNamespace(run=AsyncMock()))


def test_descriptor_cache_uses_raw_help_data_and_invalidates_on_catalog_error(service):
    operation = "get.console_app"
    descriptor = {"op": operation, "effect": "read", "examples": [{"input": {}}]}
    service.runner.run.side_effect = [Run(0, json.dumps(descriptor), ""), Run(6, "", "stale catalog"),
                                      Run(0, json.dumps(descriptor), ""), Run(0, "{}", "")]

    async def exercise():
        help_view = await service.help(TOKEN, operation)
        assert help_view["result"]["mcp_tool"] == "difyctl_read"
        expiry, cached = service.descriptors[(ACCOUNT, ("get", "console_app"))]
        assert cached == descriptor and expiry > time.monotonic() + 3590
        other_key = ("other", ("get", "console_app"))
        service.cache_descriptor(other_key, descriptor)
        first = await service.execute(TOKEN, 0, "get console_app", {})
        assert first["exit_code"] == 6 and set(service.descriptors) == {other_key}
        second = await service.execute(TOKEN, 0, operation, {})
        assert second["outcome"] == "success"

    asyncio.run(exercise())
    calls = [call.args[0] for call in service.runner.run.await_args_list]
    assert [call[0] for call in calls] == ["help", "get", "help", "get"]


def test_exact_help_reuses_metadata_only_and_rechecks_scope_and_expiry(service, caplog):
    op = "get.one"
    descriptor = {"op": op, "effect": "read", "summary": "dfoa_test", "examples": [{"input": {}}]}
    service.runner.run.side_effect = [Run(0, json.dumps(descriptor), ""), Run(0, '{"value":1}', ""),
                                      Run(0, '{"value":2}', ""), Run(0, '{"op":"get.one","summary":"new"}', "")]

    async def exercise():
        assert (await service.execute(TOKEN, 0, op, {}))["result"]["value"] == 1
        key = (ACCOUNT, ("get", "one"))
        expiry, raw = service.descriptors[key]
        first = await service.help(TOKEN, op)
        assert first["result"]["summary"] == "dfoa_[REDACTED]"
        first["result"]["examples"][0]["input"]["mutated"] = True
        unprivileged = SimpleNamespace(subject=ACCOUNT, client_id="client", scopes=[])
        assert (await service.help(unprivileged, op))["error"]["code"] == "insufficient_scope"
        service.store.adopt_session(ACCOUNT, EMAIL, str(service.account(TOKEN, 0).config_dir), int(time.time()) + 3600)
        second = await service.help(TOKEN, op)
        assert second["result"]["examples"][0]["input"] == {}
        assert second["result"]["mcp_tool"] == "difyctl_read" and second["notices"] and not first["notices"]
        assert service.descriptors[key] == (expiry, descriptor)
        assert (await service.execute(TOKEN, 0, op, {}))["result"]["value"] == 2
        service.descriptors[key] = (0, raw)
        assert (await service.help(TOKEN, op))["result"]["summary"] == "new"

    with caplog.at_level("INFO", logger="difyctl_mcp.audit"):
        asyncio.run(exercise())
    assert [call.args[0][0] for call in service.runner.run.await_args_list] == ["help", "get", "get", "help"]
    events = [json.loads(record.message) for record in caplog.records if record.name == "difyctl_mcp.audit"]
    assert [e["outcome"] for e in events if e["tool"] == "difyctl_help"] == ["success", "failed", "success", "success"]
    assert "dfoa_test" not in caplog.text


def test_cached_help_isolated_by_account_workspace_and_catalog(service):
    other = SimpleNamespace(subject="other", client_id="client", scopes=TOKEN.scopes)
    service.store.adopt_session("other", "other@example.invalid", "other", int(time.time()) + 3600)
    replies = ["first", "other", "changed", "workspace", "refreshed", "catalog"]
    service.runner.run.side_effect = [Run(0, json.dumps({"op": "get.one", "summary": value}), "") for value in replies]

    async def exercise():
        for token, expected in [(TOKEN, "first"), (other, "other"), (TOKEN, "first")]:
            assert (await service.help(token, "get.one"))["result"]["summary"] == expected
        await service.use_workspace(TOKEN, "ws-2")
        assert (await service.help(TOKEN, "get.one"))["result"]["summary"] == "workspace"
        await service.refresh_catalog(TOKEN)
        assert (await service.help(TOKEN, "get.one"))["result"]["summary"] == "catalog"
        assert (await service.help(other, "get.one"))["result"]["summary"] == "other"

    asyncio.run(exercise())
    assert service.runner.run.await_count == 6


def test_concurrent_help_shapes_each_large_result_separately(service):
    service.settings.max_output_chars = 64
    service.runner.run.return_value = Run(0, json.dumps({"op": "get.one", "text": "dfoa_test " * 100}), "")

    async def exercise():
        first, second = await asyncio.gather(service.help(TOKEN, "get.one"), service.help(TOKEN, "get.one"))
        third = await service.help(TOKEN, "get.one")
        work = service.account(TOKEN, 0).workdir
        paths = {work / response["result"]["output_file"] for response in (first, second, third)}
        assert len(paths) == 3 and all("dfoa_[REDACTED]" in path.read_text() for path in paths)

    asyncio.run(exercise())
    assert service.runner.run.await_count == 1


def test_empty_searches_errors_and_cli_notices_are_not_replayed(service):
    service.runner.run.side_effect = [
        Run(0, '{"op":"get.one"}', ""), Run(0, '{"entries":[]}', ""), Run(0, '{"entries":[{"id":"get one"}]}', ""),
        Run(7, "", "", error={"code": "rate_limited"}), Run(0, '{"op":"get.two"}', "", notices=["notice"]),
        Run(0, '{"op":"get.two"}', ""),
    ]

    async def exercise():
        await service.help(TOKEN, "get.one")
        assert (await service.help(TOKEN, "get one"))["result"]["entries"] == []
        assert (await service.help(TOKEN, "get one"))["result"]["entries"]
        assert (await service.help(TOKEN, "get.two"))["retry_after_seconds"] == 60
        assert (await service.help(TOKEN, "get.two"))["notices"] == ["notice"]
        assert (await service.help(TOKEN, "get.two"))["notices"] == []

    asyncio.run(exercise())
    assert service.runner.run.await_count == 6


def test_catalog_pages_use_literal_terms_and_account_not_execution_cache(service, monkeypatch):
    monkeypatch.setattr("difyctl_mcp.service.HELP_PAGE_CAPACITY", 2)
    other = SimpleNamespace(subject="other", client_id="client", scopes=TOKEN.scopes)
    service.store.adopt_session("other", "other@example.invalid", "other", int(time.time()) + 3600)
    calls = []

    async def cli(args, **kwargs):
        calls.append(args)
        if args == ["help", "--json"]:
            return Run(0, '{"get":{"count":3}}', "")
        return Run(0, json.dumps({"entries": [{"id": "get one", "summary": str(len(calls))}]}), "")

    service.runner.run.side_effect = cli

    async def exercise():
        first = await service.help(TOKEN, "get one")
        first["result"]["entries"].clear()
        assert (await service.help(TOKEN, "get one"))["result"]["entries"][0]["summary"] == "1"
        assert (await service.help(other, "get one"))["result"]["entries"][0]["summary"] == "2"
        assert not service.descriptors
        assert (await service.help(TOKEN, None))["mcp_usage"]
        assert (await service.help(TOKEN, ""))["mcp_usage"]
        assert len(calls) == 3 and len(service.help_pages) == 2
        assert (ACCOUNT, ("get", "one")) not in service.help_pages
        expires, raw = service.help_pages[(ACCOUNT, ())]
        assert time.monotonic() < expires <= time.monotonic() + 60
        service.help_pages[(ACCOUNT, ())] = (0, raw)
        await service.help(TOKEN, None)
        assert len(calls) == 4
        await service.refresh_catalog(TOKEN)
        assert list(service.help_pages) == [("other", ("get", "one"))]

    asyncio.run(exercise())


def test_catalog_pages_skip_oversized_diagnostics_and_late_replies(service):
    result = json.dumps({"entries": [{"id": "get one", "summary": "描述" * 6000}]}, ensure_ascii=False)
    normal = '{"entries":[{"id":"get one"}]}'

    async def delayed(args, **kwargs):
        service.clear_descriptors(ACCOUNT)
        return Run(0, normal, "")

    async def exercise():
        service.runner.run.side_effect = [Run(0, result, ""), Run(0, normal, "notice"), Run(0, normal, "", truncated=True)]
        for _ in range(3):
            await service.help(TOKEN, "get")
            assert not service.help_pages
        service.runner.run.side_effect = delayed
        await service.help(TOKEN, "get")
        assert not service.help_pages

    asyncio.run(exercise())


@pytest.mark.parametrize("dotted", [
    Run(0, '{"entries":[{"id":"get one"}]}', ""),
    Run(0, '{"op":"get.other"}', ""),
    Run(0, '{"op":"get.one"}', "diagnostic"),
    Run(0, '{"op":"get.one"}', "", truncated=True),
    Run(7, "", "", error={"code": "rate_limited"}),
])
def test_ambiguous_or_failed_help_does_not_answer_execution_lookup(service, dotted):
    started, release = asyncio.Event(), asyncio.Event()

    async def describe(args, **_):
        if args == ["help", "get.one", "--json"]:
            started.set()
            await release.wait()
            return dotted
        assert args == ["help", "get", "one", "--json"]
        return Run(0, '{"op":"get.one","summary":"exact"}', "")

    service.runner.run.side_effect = describe

    async def exercise():
        direct = asyncio.create_task(service.help(TOKEN, "get.one"))
        await started.wait()
        lookup = asyncio.create_task(service.descriptor(service.account(TOKEN, 0), ["get", "one"]))
        await asyncio.sleep(0)
        assert service.runner.run.await_count == 1
        release.set()
        reply, raw = await asyncio.gather(direct, lookup)
        assert reply["exit_code"] == dotted.exit_code and raw["summary"] == "exact"
        assert service.runner.run.await_count == 2

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_descriptor_lookup_singleflight_lru_and_expiry(service, monkeypatch):
    monkeypatch.setattr("difyctl_mcp.service.DESCRIPTOR_CAPACITY", 2)
    started, release = asyncio.Event(), asyncio.Event()

    async def describe(args, **kwargs):
        started.set()
        await release.wait()
        return Run(0, json.dumps({"op": ".".join(args[1:-1])}), "")

    service.runner.run.side_effect = describe
    account = service.account(TOKEN, 0)
    first_key = (ACCOUNT, ("get", "one"))
    second_key = (ACCOUNT, ("get", "two"))
    third_key = (ACCOUNT, ("get", "three"))

    async def exercise():
        first = asyncio.create_task(service.descriptor(account, list(first_key[1])))
        await started.wait()
        waiter = asyncio.create_task(service.descriptor(account, list(first_key[1])))
        cancelled = asyncio.create_task(service.descriptor(account, list(first_key[1])))
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        assert await first is await waiter
        assert service.runner.run.await_count == 1 and not service.descriptor_flights
        await service.descriptor(account, list(second_key[1]))
        await service.descriptor(account, list(first_key[1]))
        await service.descriptor(account, list(third_key[1]))
        assert list(service.descriptors) == [first_key, third_key]
        service.descriptors[first_key] = (0, {"op": "stale"})
        assert await service.descriptor(account, list(first_key[1])) == {"op": "get.one"}
        assert service.runner.run.await_count == 4

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_catalog_clear_during_help_discards_stale_seeds(service):
    started, release = asyncio.Event(), asyncio.Event()
    help_calls = 0

    async def describe(args, **kwargs):
        nonlocal help_calls
        if args[0] == "help":
            help_calls += 1
            started.set()
            await release.wait()
            return Run(0, '{"op":"get.one"}', "")
        return Run(0, "{}", "")

    service.runner.run.side_effect = describe

    async def exercise():
        direct = asyncio.create_task(service.help(TOKEN, "get.one"))
        lookup = asyncio.create_task(service.descriptor(service.account(TOKEN, 0), ["get", "one"]))
        await started.wait()
        await service.refresh_catalog(TOKEN)
        release.set()
        await asyncio.gather(direct, lookup)
        assert help_calls == 1 and not service.descriptors and not service.descriptor_flights

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_shape_preserves_non_json_diagnostics_and_help_failure(service):
    secret = "dfoa_synthetic-secret"
    account = service.account(TOKEN, 0)
    notices = [f"line {n} {secret}" for n in range(25)]
    run = Run(2, f"{secret} " + "x" * 3000, f"first {secret}\n" + "y" * 3000, notices=notices)
    shaped = asyncio.run(service.shape(account, "help", run))
    assert shaped["outcome"] == "failed" and secret not in json.dumps(shaped)
    assert shaped["error"]["code"] == "cli_error" and shaped["error"]["message"] == "first dfoa_[REDACTED]"
    assert len(shaped["error"]["stderr_excerpt"]) == len(shaped["error"]["stdout_excerpt"]) == 2000
    assert len(shaped["notices"]) == 20
    assert shaped["notices"][0].startswith("line 0 ") and shaped["notices"][-1].startswith("line 24 ")
    plain = Run(0, f"plain {secret}", "")
    assert asyncio.run(service.shape(account, "help", plain))["raw_output"] == "plain dfoa_[REDACTED]"
    assert "raw_output" not in asyncio.run(service.shape(account, "help", Run(0, "null", "")))
    service.runner.run.return_value = plain
    failure = asyncio.run(service.execute(TOKEN, 0, "get.one", {}))
    assert failure["outcome"] == "failed" and failure["error"]["code"] == "help_failed"


def test_expiring_an_old_config_preserves_renewed_session_tokens_and_cache(service):
    old = service.account(TOKEN, 0)
    expiry = int(time.time()) + 3600
    service.store.adopt_session(ACCOUNT, EMAIL, str(old.config_dir.parent / "renewed"), expiry)
    service.store.save_tokens("synthetic-access", "synthetic-refresh", "client", ACCOUNT, [], "resource", expiry, expiry)
    service.cache_descriptor((ACCOUNT, ("get", "one")), {"op": "get.one"})
    expired = Run(4, "", "", error={"code": "auth_expired"})
    result = asyncio.run(service.shape(old, "get.one", expired))
    assert "revoked" not in result["next_step"]
    assert service.store.user(ACCOUNT)["session_expires_at"] == expiry
    assert service.store.access_token("synthetic-access").revoked_at is None and service.descriptors
    current = service.account(TOKEN, 0)
    assert service.end_session(current) and not service.end_session(current)
    assert service.store.access_token("synthetic-access").revoked_at is not None and not service.descriptors


def test_status_runs_both_cli_commands_concurrently_and_audits(service, caplog):
    calls = set()
    both_started = asyncio.Event()

    async def run(args, **_):
        calls.add(args[0])
        if len(calls) == 2:
            both_started.set()
        await both_started.wait()
        return Run(0, '{"client":{"version":"1.19"}}' if args[0] == "version" else '{"workspace_id":"ws"}', "")

    service.runner.run.side_effect = run
    with caplog.at_level("INFO", logger="difyctl_mcp.audit"):
        result = asyncio.run(asyncio.wait_for(service.status(TOKEN), timeout=2))
    assert calls == {"version", "login"}
    assert result["result"]["difyctl_version"] == "1.19" and result["result"]["workspace_id"] == "ws"
    event = json.loads(caplog.records[-1].message)
    assert event["tool"] == "difyctl_status" and event["account"] == ACCOUNT and event["exit_code"] == 0


def test_compact_stream_preserves_lifecycle_nodes_and_errors():
    started = {"event": "workflow_started", "workflow_run_id": "run", "task_id": "task"}
    node = {"event": "node_finished", "data": {"node_id": "answer"}}
    error = {"event": "error", "message": "failed"}
    one = {"event": "text_chunk", "data": {"text": "one", "from_variable_selector": ["node", "text"]}}
    two = {"event": "text_chunk", "data": {**one["data"], "text": " two"}}
    three = {"event": "message", "message_id": "m", "answer": "three"}
    four = {**three, "answer": " four"}
    other = {**three, "message_id": "another", "answer": "five"}
    events = [started, one, two, node, three, four, other, error]
    summary = stream_summary(events)
    assert (summary["status"], summary["run_id"], summary["task_id"]) == ("failed", "run", "task")
    assert summary["events"] == [started, {**one, "data": {**one["data"], "text": "one two"}}, node,
                                 {**three, "answer": "three four"}, other, error]
    assert stream_summary(events, raw_events=True)["events"] == events


@pytest.mark.parametrize("exit_code,timed_out", [(5, False), (0, True)])
def test_failed_download_removes_partial_file(service, exit_code, timed_out):
    async def download(args, **kwargs):
        target = Path(args[args.index("--output") + 1])
        target.write_text("partial")
        return Run(exit_code, "", "download interrupted", timed_out=timed_out)

    service.cache_descriptor((ACCOUNT, ("download", "one")), {"op": "download.one", "effect": "read", "kind": "file"})
    service.runner.run.side_effect = download
    result = asyncio.run(service.execute(TOKEN, 0, "download.one", {}))
    assert result["timed_out"] is timed_out and result["outcome"] == "failed"
    assert list((service.account(TOKEN, 0).workdir / "downloads").iterdir()) == []


def test_file_search_finds_utf8_across_blocks_and_provides_context(tmp_path, monkeypatch):
    root = files.workdir(tmp_path, ACCOUNT)
    (root / "sample.txt").write_text("前文：关键词。后文", encoding="utf-8")
    monkeypatch.setattr(files, "QUERY_CHUNK_BYTES", 10)
    match = files.get_file(root, "sample.txt", 0, 17, "text", "关键词")
    assert match["match_offset"] == len("前文：".encode())
    assert match["content"] == "文：关键词"
    missing = files.get_file(root, "sample.txt", match["next_offset"], 17, "text", "关键词")
    assert missing["match_offset"] is None and not missing["content"] and missing["eof"]


def test_storage_reclaims_least_recently_used_outputs_and_keeps_uploads(tmp_path):
    root = files.workdir(tmp_path, ACCOUNT)
    first = files.save_output(root, "get.one", "a" * 100)
    second = files.save_output(root, "get.two", "b" * 100)
    os.utime(root / second, (time.time() - 30, time.time() - 30))
    files.put_file(root, "uploads/input", "keep", "text", False, 100, 60)
    files.get_file(root, first, 0, 10, "text")
    quota = files.Quota(tmp_path, files.usage(root)[0], 5, 1024 * 1024)
    third = files.save_output(root, "get.three", "c" * 100, quota)
    assert (root / first).exists() and (root / third).exists() and not (root / second).exists()
    assert (root / "uploads/input").read_text() == "keep"


@pytest.fixture
def chunked_limiter():
    app = AsyncMock()
    app.state = SimpleNamespace()

    async def load_access_token(token):
        if "/" in token:
            return SimpleNamespace(subject=token.split("/")[0], client_id=token)
        return None

    return LargeRequestLimit(app, SimpleNamespace(load_access_token=load_access_token),
                             Settings(max_concurrent_uploads=1, max_account_uploads=1,
                                      max_concurrent_prefix_reads=2, max_account_prefix_reads=1))


async def chunked_request(limiter, receive, token="alice/first", extra_headers=()):
    scope = {"type": "http", "path": "/mcp", "method": "POST",
             "headers": [(b"authorization", b"Bearer " + token.encode()), *extra_headers]}
    send = AsyncMock()
    await limiter(scope, receive, send)
    return [call.args[0]["status"] for call in send.await_args_list if call.args[0]["type"] == "http.response.start"]


def body_message(body, *, more_body=False):
    return {"type": "http.request", "body": body, "more_body": more_body}


def test_chunked_mcp_requests_limit_prefix_reads_before_reading(chunked_limiter):
    async def exercise():
        ready, gate = asyncio.Queue(), asyncio.Event()

        async def hold_prefix():
            ready.put_nowait(None)
            await gate.wait()
            return body_message(b"ok")

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(chunked_request(chunked_limiter, hold_prefix))
            await ready.get()
            unread = AsyncMock()
            assert await chunked_request(chunked_limiter, unread, "alice/second") == [503]
            duplicate = [(b"authorization", b"Bearer invalid")]
            assert await chunked_request(chunked_limiter, unread, "alice/third", extra_headers=duplicate) == [503]
            tasks.create_task(chunked_request(chunked_limiter, hold_prefix, "bob/first"))
            await ready.get()
            assert await chunked_request(chunked_limiter, unread, "carol/first") == [503]
            unread.assert_not_awaited()
            gate.set()

        assert chunked_limiter.app.await_count == 2
        assert chunked_limiter.prefix_slots.active == 0 and not chunked_limiter.prefix_slots.per_account

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_chunked_prefix_timeout_releases_slots_and_forwards_next_request(chunked_limiter, monkeypatch):
    monkeypatch.setattr("difyctl_mcp.app.PREFIX_READ_TIMEOUT_SECONDS", 0.05)

    async def exercise():
        sent_prefix = asyncio.Event()

        async def slow_prefix():
            if sent_prefix.is_set():
                await asyncio.Future()
            sent_prefix.set()
            return body_message(b"ab", more_body=True)

        assert await chunked_request(chunked_limiter, slow_prefix) == [408]
        chunked_limiter.app.assert_not_awaited()
        assert chunked_limiter.prefix_slots.active == 0 and not chunked_limiter.prefix_slots.per_account
        assert chunked_limiter.upload_slots.active == 0
        assert await chunked_request(chunked_limiter, AsyncMock(return_value=body_message(b"ok"))) == []
        chunked_limiter.app.assert_awaited_once()

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_chunked_mcp_requests_only_take_upload_slot_over_threshold(chunked_limiter):
    async def exercise():
        prefix = b"x" * (LARGE_REQUEST_BYTES - 1)
        gate, started = asyncio.Event(), asyncio.Event()
        forwarded = []

        async def inner(scope, receive, send):
            data = bytearray()
            while True:
                message = await receive()
                data.extend(message["body"])
                if not message["more_body"]:
                    break
            forwarded.append(bytes(data))
            assert chunked_limiter.prefix_slots.active == 0
            assert chunked_limiter.upload_slots.active == 1
            if len(data) > LARGE_REQUEST_BYTES:
                started.set()
                await gate.wait()

        chunked_limiter.app.side_effect = inner
        large = AsyncMock(side_effect=[body_message(prefix, more_body=True), body_message(b"yz", more_body=True),
                                       body_message(b"!")])
        small = AsyncMock(side_effect=[body_message(prefix, more_body=True), body_message(b"?")])
        rejected = AsyncMock(side_effect=[body_message(prefix, more_body=True), body_message(b"yz", more_body=True)])
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(chunked_request(chunked_limiter, large))
            await started.wait()
            assert await chunked_request(chunked_limiter, small) == []
            assert await chunked_request(chunked_limiter, rejected) == [503]
            assert rejected.await_count == 2
            assert chunked_limiter.prefix_slots.active == 0 and not chunked_limiter.prefix_slots.per_account
            gate.set()

        assert forwarded == [prefix + b"yz!", prefix + b"?"]
        assert chunked_limiter.upload_slots.active == 0 and not chunked_limiter.upload_slots.per_account

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
def test_chunked_request_releases_slots_on_exception(chunked_limiter, error):
    async def exercise():
        with pytest.raises(error):
            await chunked_request(chunked_limiter, AsyncMock(side_effect=error))
        assert chunked_limiter.prefix_slots.active == 0 and not chunked_limiter.prefix_slots.per_account
        chunked_limiter.app.assert_not_awaited()

        chunked_limiter.app.side_effect = error
        large = AsyncMock(return_value=body_message(b"x" * (LARGE_REQUEST_BYTES + 1)))
        with pytest.raises(error):
            await chunked_request(chunked_limiter, large)
        assert chunked_limiter.prefix_slots.active == 0 and not chunked_limiter.prefix_slots.per_account
        assert chunked_limiter.upload_slots.active == 0 and not chunked_limiter.upload_slots.per_account

    asyncio.run(exercise())


def test_capture_limit_distinguishes_exact_size_and_overflow(tmp_path, monkeypatch):
    monkeypatch.setattr("difyctl_mcp.runner.MAX_CAPTURE_BYTES", 16)
    runner = Runner(sys.executable, tmp_path)
    for size in (15, 16, 17):
        run = asyncio.run(runner.run(["-c", f"print('a' * {size}, end='')"], config_dir=tmp_path))
        assert len(run.stdout) == min(size, 16) and run.truncated is (size > 16)


def test_runner_reaps_cancelled_subprocess(tmp_path, monkeypatch):
    spawned = asyncio.Event()
    processes = []
    create = asyncio.create_subprocess_exec

    async def track(*args, **kwargs):
        process = await create(*args, **kwargs)
        processes.append(process)
        spawned.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)
    runner = Runner(sys.executable, tmp_path)

    async def exercise():
        task = asyncio.create_task(runner.run(["-c", "import time; time.sleep(30)"], config_dir=tmp_path))
        await spawned.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].returncode == -signal.SIGKILL and runner.active == 0

    asyncio.run(asyncio.wait_for(exercise(), timeout=3))


def test_login_adoption_and_output_saving_run_off_event_loop(service, monkeypatch):
    login = Login(service, Provider(service.settings, service.store))
    login.ensure_dirs()
    fresh = service.settings.sessions_dir / "fresh"
    fresh.mkdir()
    pending_id = "synthetic-login"
    service.store.create_pending(pending_id, TOKEN.client_id, {"renew": True}, "synthetic-cookie", ttl=60)
    service.store.update_pending(pending_id, status="completing", config_dir=str(fresh))
    service.runner.run.side_effect = [Run(0, json.dumps({"id": ACCOUNT, "email": EMAIL}), ""), Run(0, "{}", "")]
    service.settings.allowed_emails = [EMAIL]
    loop_thread = threading.get_ident()
    real_adopt, real_save = login.adopt, files.save_output

    def adopt(*args):
        assert threading.get_ident() != loop_thread
        return real_adopt(*args)

    def save(*args):
        assert threading.get_ident() != loop_thread
        return real_save(*args)

    monkeypatch.setattr(login, "adopt", adopt)
    monkeypatch.setattr("difyctl_mcp.service.save_output", save)

    async def exercise():
        response = await login.complete(service.store.pending(pending_id), fresh, {"email": EMAIL})
        assert response.status_code == 200 and service.store.user(ACCOUNT)["config_dir"] == str(fresh)
        account = service.account(TOKEN, 0)
        account.workdir.mkdir(parents=True)
        saved = await service.shape(account, "get.one", Run(0, '{"large":"output"}', ""), max_output_chars=8)
        assert saved["result"]["output_file"]

    asyncio.run(exercise())


def test_refresh_exchange_race_does_not_revoke_winners_tokens(service):
    provider = Provider(service.settings, service.store)
    client = provider._client({"client_id": TOKEN.client_id})
    expiry = service.store.user(ACCOUNT)["session_expires_at"]
    service.store.save_tokens("synthetic-access", "synthetic-refresh", client.client_id, ACCOUNT,
                              TOKEN.scopes, "resource", expiry, expiry)

    async def exercise():
        winner = await provider.load_refresh_token(client, "synthetic-refresh")
        loser = await provider.load_refresh_token(client, "synthetic-refresh")
        tokens = await provider.exchange_refresh_token(client, winner, winner.scopes)
        with pytest.raises(TokenError) as error:
            await provider.exchange_refresh_token(client, loser, loser.scopes)
        assert error.value.error == "invalid_grant"
        assert await provider.load_access_token(tokens.access_token) is not None
        assert await provider.load_refresh_token(client, tokens.refresh_token) is not None

    asyncio.run(exercise())


def test_refresh_rotation_timestamp_migrates_existing_store(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA.replace(",\n    rotated_at INTEGER", ""))
        db.execute("INSERT INTO refresh_tokens VALUES ('legacy', 'client', 'acc', '', '', 100, 50, 'family')")
    store = Store(path)
    row = store._one("SELECT * FROM refresh_tokens WHERE token_hash = 'legacy'")
    assert row["revoked_at"] == 50 and row["rotated_at"] is None

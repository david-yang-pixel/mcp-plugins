import asyncio
import base64
import json
import sys
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from deltu_mcp.app import http_app, make_server
from deltu_mcp.cli import CLI, command
from deltu_mcp.service import Service

KEY = "x" * 32
ME = {"id": "1", "name": "Test"}
PREVIEW = {"preview": True, "picks": ["r1"], "week": "2026-02-02"}
SUBMIT = ("self", "--status=stable", "--rock=daily")


@pytest.fixture
def cli():
    return CLI(("deltu",))


@pytest.fixture
def client(cli):
    with TestClient(http_app(make_server(Service(cli)), KEY), base_url="http://localhost") as c:
        yield c


def request(client, method, params=None, key=KEY):
    return client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def call(client, tool, **arguments):
    return request(client, "tools/call", {"name": "deltu_" + tool, "arguments": arguments}).json()["result"]


def test_discovery(client):
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/mcp").status_code == 401
    assert request(client, "tools/list", key="bad").status_code == 401
    tools = request(client, "tools/list").json()["result"]["tools"]
    assert len(tools) == 15
    assert all(t["name"].startswith("deltu_") for t in tools)
    assert next(t for t in tools if t["name"] == "deltu_submit")["annotations"]["destructiveHint"]


def test_missing_key(cli):
    with pytest.raises(ValueError):
        http_app(make_server(Service(cli)), "")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("preview_evaluate", {"person_id": "--yes", "status": "stable"}),
        ("preview_evaluate", {"person_id": "p", "status": "stalled", "note": " "}),
        ("feedback", {"feedback_id": "../bad"}),
        ("preview_self", {"rocks": [], "status": "stable"}),
        ("preview_self", {"rocks": ["a"] * 4, "status": "stable"}),
        ("preview_self", {"rocks": ["daily"], "status": "bad"}),
        ("preview_status", {"feedback_id": "f", "status": "done"}),
        ("submit", {"draft_id": "draft", "confirmed": "true"}),
    ],
)
def test_invalid_input(client, cli, tool, args):
    cli.run = AsyncMock()
    assert call(client, tool, **args)["isError"]
    cli.run.assert_not_called()


def test_exact_confirmation(client, cli):
    cli.run = AsyncMock(side_effect=[ME, PREVIEW, ME, PREVIEW, {"reported": True}])
    response = call(client, "preview_self", rocks=["title"], status="stable", note="--yes")
    draft = json.loads(response["content"][0]["text"])["draft_id"]
    assert call(client, "submit", draft_id=draft, confirmed=False)["isError"]
    assert not call(client, "submit", draft_id=draft, confirmed=True)["isError"]
    assert call(client, "submit", draft_id=draft, confirmed=True)["isError"]
    assert cli.run.await_count == 5
    cli.run.assert_awaited_with("self", "--status=stable", "--note=--yes", "--rock=r1", submit=True)


@pytest.mark.parametrize("changed", ["account", "week", "expiry"])
def test_stale_draft(cli, changed):
    async def scenario():
        service = Service(cli)
        account = dict(ME, id="2") if changed == "account" else ME
        cli.run = AsyncMock(side_effect=[ME, PREVIEW, account, dict(PREVIEW, week="2026-02-09")])
        key = (await service.preview(*SUBMIT))["draft_id"]
        if changed == "expiry":
            service.drafts[key] = replace(service.drafts[key], expires=0)
        with pytest.raises(ToolError):
            await service.submit(key, True)
        assert not any(c.kwargs.get("submit") for c in cli.run.await_args_list)

    asyncio.run(scenario())


def test_duplicate_submission(cli):
    async def scenario():
        service = Service(cli)
        cli.run = AsyncMock(side_effect=[ME, PREVIEW, ME, PREVIEW, {"reported": True}])
        key = (await service.preview(*SUBMIT))["draft_id"]
        results = await asyncio.gather(
            service.submit(key, True), service.submit(key, True), return_exceptions=True
        )
        assert sum(isinstance(r, ToolError) for r in results) == 1
        assert cli.run.await_count == 5

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("exit(4)", "deltu_week"),
        ("exit(3)", "未登录"),
        ("print('invalid')", "不确定"),
        ("import time; time.sleep(10)", "不确定"),
    ],
)
def test_cli_failure(script, message):
    cli = CLI((sys.executable, "-c", script), timeout=0.5)
    with pytest.raises(ToolError, match=message):
        asyncio.run(cli.run("self", submit=True))


def test_cli_isolation(monkeypatch):
    monkeypatch.setenv("DELTU_MCP_API_KEY", KEY)
    monkeypatch.setenv("DELTU_TEST_ACCESS_HOST", "invalid")
    script = """import os
assert 'DELTU_MCP_API_KEY' not in os.environ
assert 'DELTU_TEST_ACCESS_HOST' not in os.environ
print('{"preview":true}')
exit(2)
"""
    cli = CLI((sys.executable, "-c", script))
    assert asyncio.run(cli.run("self", preview=True)) == {"preview": True}


def test_wrong_archive(monkeypatch):
    monkeypatch.setenv("DELTU_CLI_TGZ_B64", base64.b64encode(b"wrong").decode())
    with pytest.raises(ValueError, match="checksum"), command():
        pytest.fail("unexpected CLI load")


def test_headless_login():
    script = """import sys, time
if 'whoami' in sys.argv:
    sys.exit(3)
for step in (1, 2):
    print(f'Check code:\\n\\n  code{step}\\n  https://example.invalid/{step}\\n', file=sys.stderr, flush=True)
    time.sleep(0.2)
"""

    async def scenario():
        service = Service(CLI((sys.executable, "-c", script)))
        assert await service.login() == {"state": "starting"}
        task = service.login_task
        observed = []
        while not task.done():
            state = service.login_state
            if state["state"] == "verify" and state not in observed:
                observed.append(state)
            await asyncio.sleep(0.01)
        await task
        assert [s["code"] for s in observed] == ["code1", "code2"]
        assert service.login_state == {"state": "connected"}

    asyncio.run(scenario())


def test_reject_partial_report_name(client, cli):
    cli.run = AsyncMock(side_effect=[ME, [{"id": "p1", "name": "Lee"}]])
    result = call(client, "preview_evaluate", person_id="Le", status="stable")
    assert result["isError"] and "编号" in result["content"][0]["text"]
    assert cli.run.await_count == 2

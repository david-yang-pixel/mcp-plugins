"""Opt-in contract test with the private CLI and a loopback-only fake Deltu."""

import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from deltu_mcp.app import http_app, make_server
from deltu_mcp.cli import CLI, command
from deltu_mcp.service import Service

KEY = "k" * 32


def test_official_cli(tmp_path, monkeypatch):
    archive = os.getenv("DELTU_TEST_TGZ")
    if not archive:
        pytest.skip("set DELTU_TEST_TGZ to test the private archive")
    monkeypatch.setenv("DELTU_CLI_TGZ_B64", base64.b64encode(Path(archive).read_bytes()).decode())
    monkeypatch.setenv("DELTU_CONFIG_DIR", str(tmp_path))
    week = "2026-01-05"
    me = {
        "id": "owner",
        "name": "Test",
        "week": week,
        "timeZone": "UTC",
        "startWeek": week,
        "deadline": "2026-01-12T00:00:00Z",
        "launchWeek": week,
    }
    person = {"id": "p1", "name": "Tester", "reviewerId": "owner", "startWeek": week}
    view = {"personId": "p1", "week": week, "detail": {"reviewerId": "owner"}}
    feedback = {"id": "f1", "version": 5, "status": "open", "text": "example", "entries": [], "shots": []}
    endpoints = {
        "/me": me,
        "/people": [me, person],
        "/weeks/" + week: [view],
        "/people/owner/weeks/" + week: {},
        "/people/owner/history": [],
        "/plan": {"directions": [], "rocks": []},
        "/feedback/all": [feedback],
        "/feedback/f1": feedback,
    }
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self, data):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            self.respond(endpoints[self.path.removeprefix("/api")])

        def do_POST(self):
            writes.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.respond(feedback if self.path.startswith("/api/feedback") else view)

        do_PUT = do_POST

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as api, command() as prefix:
        thread = threading.Thread(target=api.serve_forever, daemon=True)
        thread.start()
        app = http_app(make_server(Service(CLI(prefix))), KEY)
        with TestClient(app, base_url="http://localhost") as client:

            def call(name, **args):
                result = client.post(
                    "/mcp",
                    headers={"Authorization": "Bearer " + KEY},
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "deltu_" + name, "arguments": args},
                    },
                ).json()["result"]
                if result.get("isError"):
                    raise ValueError(result["content"][0]["text"])
                return json.loads(result["content"][0]["text"])

            with pytest.raises(ValueError, match="未登录"):
                call("whoami")
            (tmp_path / "credentials.json").write_text(
                json.dumps(
                    {
                        "host": f"http://127.0.0.1:{api.server_port}",
                        "token": "synthetic",
                    }
                )
            )
            for name in ("whoami", "week", "history", "reports", "rocks", "todo", "feedback"):
                call(name)
            assert call("feedback", feedback_id="f1")["text"] == {"untrusted_user_content": "example"}
            drafts = [
                call("preview_self", status="stable", rocks=["daily"], note="--yes", high_load=True),
                call("preview_evaluate", person_id="p1", status="blocked", note="test"),
                call("preview_status", feedback_id="f1", status="done", result="fixed"),
                call("preview_assign", feedback_id="f1", assignee="me"),
                call("preview_reply", feedback_id="f1", note="reply"),
            ]
            assert not writes
            for draft in drafts:
                call("submit", draft_id=draft["draft_id"], confirmed=True)
            assert len(writes) == 5
            assert writes[0] == (
                f"/api/weeks/{week}/report",
                {"note": "--yes", "highLoad": True, "picks": ["daily"], "status": "stable"},
            )
            assert writes[1][0] == f"/api/people/p1/weeks/{week}/review"
            assert writes[2][1] == {"version": 5, "status": "done", "result": "fixed"}
            assert writes[3][1] == {"version": 5, "assigneeId": "owner"}
            assert writes[4][1]["text"] == "reply"
            draft = call("preview_status", feedback_id="f1", status="doing")
            feedback["version"] += 1
            with pytest.raises(ValueError, match="版本"):
                call("submit", draft_id=draft["draft_id"], confirmed=True)
            assert len(writes) == 5
        api.shutdown()

"""Exercise SDK HTTP routes, a browser cookie jar, and isolated subprocesses."""

import base64
import hashlib
import html
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from deltu_mcp.app import make_server
from deltu_mcp.cli import command
from deltu_mcp.http import http_app
from deltu_mcp.settings import Settings

ISSUER = "https://test.example/deltu-mcp"
CALLBACK = "https://client.example/callback"
PROBE = "p" * 36

# A subprocess with the headless login protocol. A fixture selects the account a
# synthetic user approves. Only the per-grant configuration holds the identity.
FAKE = """
import sys, os, json, time
from pathlib import Path
config = Path(os.environ['DELTU_CONFIG_DIR'])
assert Path.home() == config
file = config / 'account'
if 'login' in sys.argv:
    assert '--headless' in sys.argv and not file.exists()
    account = (config.parents[1]/'next').read_text()
    print('  ABCD-1234\\n  https://example.test/device', file=sys.stderr, flush=True)
    time.sleep(0.12)
    if account.startswith('{'):
        print('  APP-5678\\n  https://example.test/connect', file=sys.stderr, flush=True)
        time.sleep(0.12)
    file.write_text(account)
    exit(0)
if not file.exists():
    exit(3)
name = file.read_text()
if name.startswith('{'):
    print(name)
    exit(0)
if 'self' in sys.argv and '--yes' not in sys.argv:
    print(json.dumps(dict(preview=True, picks=['daily'], week='2026-01-05', note=name)))
    exit(2)
if '--yes' in sys.argv:
    (config/'submitted').write_text(name)
print(json.dumps(dict(name=name, id='user-'+name, email=name+'@example.org')))
"""


@pytest.fixture
def settings(tmp_path):
    return Settings(
        ISSUER, tmp_path, PROBE, [CALLBACK, "http://localhost/callback"], ["alice@example.org"], ["user-bob"]
    )


def browser(settings, prefix=(sys.executable, "-c", FAKE)):
    app = http_app(settings, prefix, make_server)

    # The production proxy strips the service prefix, preserving the public cookie path.
    async def proxy(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "path": scope["path"].removeprefix("/deltu-mcp")}
        await app(scope, receive, send)

    return TestClient(proxy, base_url=ISSUER.split("/deltu-mcp")[0], follow_redirects=False)


@pytest.fixture
def client(settings):
    with browser(settings) as c:
        yield c


def rpc(c, token, tool=None, **args):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if tool:
        body.update(method="tools/call", params={"name": "deltu_" + tool, "arguments": args})
    return c.post(
        "/mcp", headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, json=body
    )


def call(c, token, tool, **args):
    result = rpc(c, token, tool, **args).json()["result"]
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


def register(c):
    r = c.post("/register", json={"client_name": "Example", "redirect_uris": [CALLBACK]})
    assert r.status_code == 201, r.text
    info = r.json()
    return {key: info[key] for key in ("client_id", "client_secret")}


def authorize(c, app, scope="deltu:read deltu:write", resource=ISSUER + "/mcp", redirect=CALLBACK):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r = c.get(
        "/authorize",
        params={
            "client_id": app["client_id"],
            "response_type": "code",
            **({"scope": scope} if scope else {}),
            "redirect_uri": redirect,
            "state": "test-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource,
        },
    )
    assert r.status_code == 302, r.text
    return r.headers["location"], verifier


def approve(c, settings, app, who, scope="deltu:read deltu:write", deny=False, codes=None, redirect=CALLBACK):
    profile = isinstance(who, dict)
    (settings.data_dir / "next").write_text(json.dumps(who) if profile else who)
    url, verifier = authorize(c, app, scope, redirect=redirect)
    r = c.get(url)
    assert r.status_code == 200, r.text
    if profile:
        visible = re.sub(r"<[^>]+>", "", r.text.split("<body>")[1])
        assert who["name"] not in visible
        if "id" in who:
            assert html.escape(str(who["id"])) not in visible
    form = {k: re.search(f'name="{k}" value="([^"]+)"', r.text)[1] for k in ["request", "csrf"]}
    endpoint = ISSUER + "/login/start"
    assert c.post(endpoint, data={**form, "action": "start"}).status_code == 303
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        r = c.get(url)
        assert "synthetic-private" not in r.text
        if codes is not None:
            for code in re.findall(r"<code>([^<]+)</code>", r.text):
                if code not in codes:
                    codes.append(code)
        if r.status_code != 200:
            break
        time.sleep(0.03)
    if deny:
        assert r.status_code == 403, r.text
        assert "location" not in r.headers
        assert c.get(url).status_code == 404
        assert c.post(endpoint, data={**form, "action": "approve"}).status_code == 404
        return r
    assert r.status_code == 303, r.text
    if profile:
        anonymous = c.get(url, headers={"Cookie": ""})
        assert anonymous.status_code == 403
        assert who["name"] not in anonymous.text and str(who["id"]) not in anonymous.text
    assert (who["name"] if profile else who) in c.get(url).text
    done = c.post(endpoint, data={**form, "action": "approve"})
    assert done.status_code == 303, done.text
    assert done.headers["location"].split("?")[0] == redirect
    query = parse_qs(urlsplit(done.headers["location"]).query)
    assert query["state"] == ["test-state"]
    assert c.get(url).status_code == 404
    return {
        "grant_type": "authorization_code",
        "code": query["code"][0],
        "code_verifier": verifier,
        "redirect_uri": redirect,
        **app,
    }


def tokens(c, settings, app, who, scope="deltu:read deltu:write"):
    form = approve(c, settings, app, who, scope)
    r = c.post("/token", data=form)
    assert r.status_code == 200, r.text
    assert c.post("/token", data=form).status_code == 400
    return r.json()


def test_discovery_and_probe(client):
    assert client.get("/health").json() == {"ok": True}
    denied = client.post("/mcp")
    assert denied.status_code == 401
    assert "/.well-known/oauth-protected-resource/deltu-mcp/mcp" in denied.headers["www-authenticate"]
    protected = client.get("/.well-known/oauth-protected-resource/deltu-mcp/mcp").json()
    assert protected["resource"] == ISSUER + "/mcp" and protected["authorization_servers"] == [ISSUER]
    metadata = client.get("/.well-known/oauth-authorization-server/deltu-mcp").json()
    assert metadata["issuer"] == ISSUER and metadata["code_challenge_methods_supported"] == ["S256"]
    assert metadata["registration_endpoint"] == ISSUER + "/register"
    assert rpc(client, "wrong").status_code == 401
    assert client.post("/mcp", headers={"X-API-Key": PROBE}).status_code == 401
    tools = rpc(client, PROBE).json()["result"]["tools"]
    assert len(tools) == 13 and not any("login" in t["name"] for t in tools)
    assert rpc(client, PROBE, "whoami").json()["result"]["isError"]


def test_two_users_and_restart(client, settings):
    app = register(client)
    a = tokens(client, settings, app, "alice")
    b = tokens(client, settings, app, "bob")
    alice, bob = a["access_token"], b["access_token"]
    assert call(client, alice, "whoami")["name"] == "alice"
    assert call(client, bob, "whoami")["name"] == "bob"
    draft = call(client, alice, "preview_self", status="stable", rocks=["daily"])
    args = {"draft_id": draft["draft_id"], "confirmed": True}
    assert rpc(client, bob, "submit", **args).json()["result"]["isError"]
    assert call(client, alice, "submit", **args)["name"] == "alice"
    assert len(list(settings.sessions_dir.iterdir())) == 2
    assert [f.read_text() for f in settings.sessions_dir.glob("*/submitted")] == ["alice"]
    refresh = dict(app, grant_type="refresh_token", refresh_token=a["refresh_token"])
    rotated = client.post("/token", data=refresh).json()
    assert rpc(client, alice).status_code == 401
    assert client.post("/token", data=refresh).status_code == 400
    assert call(client, rotated["access_token"], "whoami")["name"] == "alice"
    assert client.post("/revoke", data=dict(app, token=rotated["access_token"])).status_code == 200
    assert rpc(client, rotated["access_token"]).status_code == 401
    with browser(settings) as restarted:
        assert call(restarted, bob, "whoami")["name"] == "bob"
        assert len(list(settings.sessions_dir.iterdir())) == 1


def test_read_only_and_allowlist(client, settings):
    app = register(client)
    approve(client, settings, app, "mallory", deny=True)
    assert not list(settings.sessions_dir.iterdir())
    t = tokens(client, settings, app, "alice", "deltu:read")
    access = t["access_token"]
    assert call(client, access, "week")["name"] == "alice"
    assert rpc(client, access, "preview_self", status="stable", rocks=["daily"]).json()["result"]["isError"]
    assert (
        client.post(
            "/token",
            data=dict(app, grant_type="refresh_token", refresh_token=t["refresh_token"], scope="deltu:write"),
        ).status_code
        == 400
    )
    settings.allowed_emails.clear()
    assert rpc(client, access).status_code == 401


@pytest.mark.parametrize("user_id", ["staff-17", "00017", 17, 2**53 - 1])
def test_exact_id_without_email(client, settings, user_id):
    settings.allowed_ids = [str(user_id)]
    profile = {"name": "private-name", "id": user_id}
    token = tokens(client, settings, register(client), profile)["access_token"]
    assert str(call(client, token, "whoami")["id"]) == str(user_id)


def test_denied_identity_is_private_and_discarded(client, settings):
    profile = {"name": "private-name", "id": "u<17>&", "extra": "synthetic-private"}
    codes = []
    r = approve(client, settings, register(client), profile, deny=True, codes=codes)
    assert codes == ["ABCD-1234", "APP-5678"]
    assert html.escape(profile["id"]) in r.text and profile["id"] not in r.text
    assert "未返回" in r.text and "邮箱" in r.text
    for value in [profile["name"], *settings.allowed_ids, *settings.allowed_emails]:
        assert value not in r.text
    assert not list(settings.sessions_dir.iterdir())


def test_string_id_is_not_an_integer(client, settings):
    settings.allowed_ids = ["17"]
    profile = {"name": "private-name", "id": "00017"}
    assert "00017" in approve(client, settings, register(client), profile, deny=True).text


@pytest.mark.parametrize(
    "identity",
    [{}, {"id": True}, {"id": 2**53}, {"id": 1.5}, {"id": "bad id"}, {"id": "bad,id"}],
)
def test_invalid_id_rejected_even_with_allowed_email(client, settings, identity):
    profile = {"name": "private-name", "email": "alice@example.org", **identity}
    r = approve(client, settings, register(client), profile, deny=True)
    body = r.text.split("<body>")[1]
    assert "<code" not in body and profile["name"] not in body and profile["email"] not in body
    if identity:
        assert str(identity["id"]) not in body
    assert not list(settings.sessions_dir.iterdir())


def test_binding_and_pkce(client, settings):
    assert (
        client.post("/register", json={"redirect_uris": ["https://other.example/callback"]}).status_code
        == 400
    )
    app = register(client)
    bad, _ = authorize(client, app, resource="https://other.example/mcp")
    assert "invalid_target" in bad
    url, _ = authorize(client, app)
    rid = parse_qs(urlsplit(url).query)["request"][0]
    assert (
        client.post(
            ISSUER + "/login/start", data={"action": "start", "request": rid, "csrf": "x"}
        ).status_code
        == 403
    )
    client.cookies.clear()
    assert client.get(url).status_code == 403
    form = approve(client, settings, app, "alice")
    assert client.post("/token", data=dict(form, code_verifier="x" * 64)).status_code == 400
    assert client.post("/token", data=form).status_code == 400


def test_separate_clients_same_user(client, settings):
    a, b = register(client), register(client)
    t1 = tokens(client, settings, a, "alice")
    t2 = tokens(client, settings, b, "alice")
    draft = call(client, t1["access_token"], "preview_self", status="stable", rocks=["daily"])
    args = {"draft_id": draft["draft_id"], "confirmed": True}
    assert rpc(client, t2["access_token"], "submit", **args).json()["result"]["isError"]
    assert client.post("/revoke", data={**a, "token": t1["refresh_token"]}).status_code == 200
    assert rpc(client, t1["access_token"]).status_code == 401
    assert call(client, t2["access_token"], "whoami")["name"] == "alice"


def test_public_pkce_client(client, settings):
    r = client.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
    assert r.status_code == 201
    info = r.json()
    assert not info.get("client_secret")
    token = tokens(client, settings, {"client_id": info["client_id"]}, "bob")
    assert call(client, token["access_token"], "whoami")["name"] == "bob"


def test_official_browser_flow(settings, monkeypatch):
    archive = os.getenv("DELTU_TEST_TGZ")
    if not archive:
        pytest.skip("set DELTU_TEST_TGZ to test the private archive")
    monkeypatch.setenv("DELTU_CLI_TGZ_B64", base64.b64encode(Path(archive).read_bytes()).decode())
    # The private CLI runs unchanged. Replace fetch in this test process only. No network.
    mock = settings.data_dir / "mock.mjs"
    mock.write_text("""
globalThis.fetch = async (address, options) => {
  const {origin,pathname} = new URL(address);
  const secret = "synthetic-private";
  const resources = {
    "/.well-known/oauth-authorization-server": {
      token_endpoint:origin+"/token",registration_endpoint:origin+"/register",
      device_authorization_endpoint:origin+"/device"},
    "/register":{client_id:"test-client"},
    "/device":{device_code:secret,user_code:"ACCESS-123",verification_uri:origin+"/verify", interval:0.4},
    "/token":{access_token:secret,refresh_token:secret,expires_in:3600},
    "/api/agent/start":{code:"APP-456",deviceCode:secret,seconds:30,interval:0.4},
    "/api/agent/claim":{state:"ready",token:secret,expiresAt:"2030-10-01T00:00:00Z"},
    "/api/me":{id:"user-alice",name:"alice",email:"alice@example.org"}
  };
  if (!Object.hasOwn(resources, pathname)) throw Error("unexpected request");
  if (pathname==="/api/me" && options.headers["X-Deltu-Agent-Token"]!==secret)
    return Response.json({}, {status:401});
  return Response.json(resources[pathname]);
};
""")
    with command() as args, browser(settings, ("node", "--import", mock.as_uri(), args[1])) as c:
        codes = []
        form = approve(c, settings, register(c), "alice", codes=codes)
        assert codes == ["ACCESS-123", "APP-456"]
        result = c.post("/token", data=form)
        assert result.status_code == 200 and "synthetic-private" not in result.text
        response = rpc(c, result.json()["access_token"], "whoami")
        assert "synthetic-private" not in response.text and "alice" in response.text


def test_session_identity_must_match(client, settings):
    token = tokens(client, settings, register(client), "alice")["access_token"]
    assert call(client, token, "week")["name"] == "alice"
    next(settings.sessions_dir.glob("*/account")).write_text("bob")
    result = rpc(client, token, "week").json()["result"]
    assert result["isError"] and "bob" not in str(result)
    assert rpc(client, token).status_code == 401


def test_no_implicit_accounts(settings):
    with pytest.raises(ValueError):
        Settings(ISSUER, settings.data_dir, PROBE, [CALLBACK], [], [])
    with pytest.raises(ValueError):
        Settings(ISSUER, settings.data_dir, "", [CALLBACK], [], ["user-bob"])


def test_registered_client_and_basic_auth(client, settings):
    settings.static_client_id = "pre-registered"
    settings.static_client_secret = "test-secret"
    app = {"client_id": settings.static_client_id}
    form = approve(client, settings, app, "alice")
    del form["client_id"]
    basic = base64.b64encode(b"pre-registered:test-secret").decode()
    result = client.post("/token", data=form, headers={"Authorization": "Basic " + basic})
    assert result.status_code == 200, result.text
    assert call(client, result.json()["access_token"], "whoami")["name"] == "alice"


def test_open_connector_deployment_callback(settings):
    config = json.loads((Path(__file__).parents[1] / "deploy/runtime.json").read_text())
    key = "MCP_ALLOWED_REDIRECT_URIS"
    assert config["environment"][key] == config["smoke_environment"][key]
    settings.allowed_redirect_uris = config["environment"][key].split()
    callback = "https://openconnector.smlershou.top/oauth/callback"
    registration = {
        "client_name": "Open Connector",
        "redirect_uris": [callback],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    with browser(settings) as c:
        response = c.post("/register", json=registration)
        assert response.status_code == 201, response.text
        app = {"client_id": response.json()["client_id"]}
        form = approve(c, settings, app, "alice", scope=None, redirect=callback)
        token = c.post("/token", data={**form, "resource": settings.resource})
        assert token.status_code == 200
        assert call(c, token.json()["access_token"], "whoami")["name"] == "alice"
        for other in (callback + "/other", "https://other.example/oauth/callback"):
            rejected = c.post("/register", json={**registration, "redirect_uris": [other]})
            assert rejected.status_code == 400
            assert rejected.json()["error"] == "invalid_redirect_uri"

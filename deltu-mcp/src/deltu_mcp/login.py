"""Browser-bound consent and per-authorization Deltu CLI sessions."""

import asyncio
import hmac
import html
import secrets
import shutil
import time
from contextlib import suppress
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import construct_redirect_uri
from mcp.server.mcpserver.exceptions import ToolError
from starlette.responses import HTMLResponse, RedirectResponse

from .cli import CLI, account_id
from .oauth import Provider
from .service import Service
from .store import digest

COOKIE = "deltu_login_"


def csrf(cookie, request_id):
    return hmac.new(cookie.encode(), request_id.encode(), "sha256").hexdigest()


def page(title, body="", *, status=200, refresh=False):
    reload = '<meta http-equiv="refresh" content="3">' if refresh else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{reload}
<title>{title}</title><style>
body{{margin:8vh auto;padding:0 1.5rem;max-width:32rem;font:16px/1.65 system-ui;color:#132d39}}
header{{color:#167364;font-weight:650}}h1{{font-size:1.55rem}}p{{overflow-wrap:anywhere}}
code{{display:block;font:bold 1.8rem monospace;letter-spacing:.1em;margin:1rem 0}}
code.account{{font:1rem monospace;letter-spacing:normal;overflow-wrap:anywhere;user-select:all}}
button,a{{display:inline-block;background:#106558;color:white;font:inherit;border:0;
border-radius:.45rem;padding:.5rem 1rem;text-decoration:none;cursor:pointer}}
</style></head><body><header>Deltu MCP</header><h1>{title}</h1>{body}</body></html>""",
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
        },
    )


class Login:
    def __init__(self, provider: Provider, prefix):
        self.provider = provider
        self.settings = provider.settings
        self.store = provider.store
        self.prefix = prefix
        self.services = {}
        self.settings.sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def attach_cookie(self, response, pending_id, cookie):
        response.set_cookie(
            COOKIE + pending_id,
            cookie,
            max_age=self.settings.pending_ttl_seconds,
            path=self.settings.base_path + "/login",
            httponly=True,
            samesite="lax",
            secure=self.settings.issuer.startswith("https://"),
        )

    def service(self, write=False):
        token = get_access_token()
        if not token or not token.subject:
            raise ToolError("需要 OAuth 用户授权，部署密钥不能调用工具。")
        if "deltu:write" not in token.scopes and (write or "deltu:read" not in token.scopes):
            raise ToolError("当前 OAuth 授权范围不足。")
        sid = token.subject
        if self.provider.session_end(sid) <= time.time():
            raise ToolError("授权已结束，请重新连接。")
        if sid not in self.services:
            directory = self.settings.sessions_dir / sid
            if not directory.is_dir():
                self.store.drop_session(sid)
                raise ToolError("Deltu 登录已失效，请重新连接。")

            def expire():
                self.store.drop_session(sid)
                self.services.pop(sid, None)

            user_id = self.store.session(sid)["user_id"]
            self.services[sid] = Service(
                CLI(self.prefix, config_dir=directory, on_signed_out=expire, expected_id=user_id)
            )
        return self.services[sid]

    def load(self, request, rid):
        pending = self.provider.pending.get(rid)
        cookie = request.cookies.get(COOKIE + rid, "")
        if not pending or pending["expires_at"] <= time.time():
            return None, page("授权请求已过期，请重新连接", status=404)
        if not cookie or not hmac.compare_digest(pending["cookie_hash"], digest(cookie)):
            return None, page("请在发起授权的浏览器中继续", status=403)
        return pending, csrf(cookie, rid)

    async def show(self, request):
        rid = request.query_params.get("request", "")
        pending, value = self.load(request, rid)
        if not pending:
            return value

        def form(action, label):
            return f"""<form method="post" action="{html.escape(self.settings.base_path)}/login/start">
                <input type="hidden" name="request" value="{rid}">
                <input type="hidden" name="csrf" value="{value}">
                <button name="action" value="{action}">{label}</button></form>"""

        client = await self.provider.get_client(pending["client_id"])
        if not client:
            return page("客户端注册已失效", status=400)
        scope = "读取数据、预览并提交变更" if "deltu:write" in pending["scopes"] else "只读访问"
        details = (
            f"<p>客户端　{html.escape(client.client_name or client.client_id)}<br>"
            f"回调地址　{html.escape(pending['redirect_uri'])}<br>权限　{scope}</p>"
        )
        if "sid" not in pending:
            return page(
                "连接你的 Deltu 账号",
                details
                + "<p>仅继续你本人发起的连接。请在新标签页依次完成公司登录和 Deltu 授权，核对两次验证码。</p>"
                + form("start", "开始登录"),
            )
        if "identity" in pending:
            identity = pending["identity"]
            return page(
                "确认授权",
                details
                + f"<p>当前账号　{html.escape(identity['label'])}</p>"
                + form("approve", "允许连接")
                + form("cancel", "取消"),
            )
        state = pending["service"].login_state
        if state["state"] == "failed":
            await self.discard(rid)
            return page("登录失败，请回到客户端重新连接", status=403)
        if state["state"] == "connected":
            # Fetch identity only through this authorization's fresh CLI login.
            try:
                me = await pending["service"].read("whoami")
            except ToolError:
                return page("暂时无法确认身份，请刷新重试", status=503)
            user_id = account_id(me)
            if user_id is None:
                await self.discard(rid)
                return page(
                    "无法确认 Deltu 账号", "<p>Deltu 未返回可用的用户 ID，请联系管理员。</p>", status=403
                )
            email = me["email"].strip().lower() if isinstance(me.get("email"), str) else ""
            if not self.settings.allows(user_id, email):
                await self.discard(rid)
                reason = "邮箱与用户 ID 均未匹配。" if email else "Deltu 未返回邮箱，用户 ID 未匹配。"
                return page(
                    "当前账号不在允许列表中",
                    f"<p>{reason}如需开通，请将下方的 Deltu 用户 ID 发给管理员。</p>"
                    f'<code class="account">{html.escape(user_id)}</code>'
                    "<p>请勿发送验证码或令牌。开通后，请回到客户端重新连接。</p>",
                    status=403,
                )
            pending["identity"] = {
                "user_id": user_id,
                "email": email,
                "label": f"{me.get('name', '')} ({email or user_id})",
            }
            return self.back(rid)
        if state["state"] == "verify":
            # The official CLI validates the verification origin. Never render CLI stderr.
            url = urlsplit(state["url"])
            if url.scheme != "https" or not url.hostname or url.username is not None:
                await self.discard(rid)
                return page("无效的验证地址", status=400)
            return page(
                "核对验证码",
                f"""<p>在新标签页完成本步，随后返回这里。页面会自动更新。</p>
                <code>{html.escape(state["code"])}</code>
                <a href="{html.escape(state["url"])}" target="_blank" rel="noopener noreferrer">打开验证页面</a>""",
                refresh=True,
            )
        return page("正在建立连接", "<p>请稍候，页面会自动更新。</p>", refresh=True)

    def back(self, rid):
        return RedirectResponse(
            f"{self.settings.base_path}/login?request={rid}", 303, headers={"Cache-Control": "no-store"}
        )

    async def start(self, request):
        form = await request.form()
        rid = str(form.get("request", ""))
        pending, value = self.load(request, rid)
        if not pending:
            return value
        if not hmac.compare_digest(str(form.get("csrf", "")).encode(), value.encode()):
            return page("请求验证失败", status=403)
        action = form.get("action")
        if action == "start" and "sid" not in pending:
            if sum("sid" in p for p in self.provider.pending.values()) >= 16:
                return page("同时登录人数较多，请稍后重试", status=429)
            sid = secrets.token_hex(24)
            directory = self.settings.sessions_dir / sid
            directory.mkdir(mode=0o700)
            service = Service(CLI(self.prefix, config_dir=directory))
            pending.update(sid=sid, service=service)
            try:
                await service.login()
            except (ToolError, OSError):
                await self.discard(rid)
                return page("启动 Deltu 登录失败", status=503)
            return self.back(rid)
        if action == "cancel":
            await self.discard(rid)
            return page("已取消授权")
        if action != "approve" or "identity" not in pending:
            return page("请完成本人登录后再确认", status=400)
        self.provider.pending.pop(rid)
        identity, sid = pending["identity"], pending["sid"]
        self.store.add_session(sid, identity["user_id"], identity["email"], int(time.time()) + 30 * 86400)
        code = self.provider.issue_code(pending, sid)
        target = construct_redirect_uri(pending["redirect_uri"], code=code, state=pending["state"])
        response = RedirectResponse(
            target, 303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )
        response.delete_cookie(COOKIE + rid, path=self.settings.base_path + "/login")
        return response

    async def discard(self, rid):
        pending = self.provider.pending.pop(rid, None)
        if pending and "sid" in pending:
            task = pending["service"].login_task
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            shutil.rmtree(self.settings.sessions_dir / pending["sid"], ignore_errors=True)

    async def cleanup(self):
        now = time.time()
        for rid, pending in list(self.provider.pending.items()):
            if pending["expires_at"] <= now:
                await self.discard(rid)
        active = self.store.active_sessions(int(now))
        for row in self.store.sessions():
            sid = row["id"]
            if sid not in active or not self.settings.allows(row["user_id"], row["email"]):
                self.store.drop_session(sid)
                self.services.pop(sid, None)
                active.discard(sid)
        for sid in self.services.keys() - active:
            self.services.pop(sid, None)
        active.update(p["sid"] for p in self.provider.pending.values() if "sid" in p)
        for directory in self.settings.sessions_dir.iterdir():
            if directory.name not in active and len(directory.name) == 48 and directory.is_dir():
                shutil.rmtree(directory, ignore_errors=True)
        self.store.purge()

"""Single-account operations. Only a consumed, revalidated draft can reach --yes."""

import asyncio
import secrets
import time
from dataclasses import dataclass

from mcp.server.mcpserver.exceptions import ToolError

from .cli import CLI, SignedOut


@dataclass(frozen=True)
class Draft:
    expires: float
    actor: str
    args: tuple[str, ...]
    preview: dict


class Service:
    def __init__(self, cli: CLI):
        self.cli = cli
        self.drafts: dict[str, Draft] = {}
        self.login_task = None
        self.login_state = {"state": "idle"}

    async def read(self, *args):
        async with self.cli.lock:
            if self.cli.expected_id is not None and args[0] != "whoami":
                await self.cli.run("whoami")
            return await self.cli.run(*args)

    async def _preview(self, args):
        if args[0] == "evaluate":
            # The CLI also matches name fragments. Accept only an exact direct-report ID.
            reports = await self.cli.run("reports")
            if not any(person["id"] == args[1] for person in reports):
                raise ToolError("请使用 deltu_reports 返回的人员编号。")
        data = await self.cli.run(*args, preview=True)
        if args[:2] == ("feedback", "reply"):
            # Each CLI preview generates a different message UUID in the id field.
            data = {**data, "id": args[2]}
        return data

    async def preview(self, *args):
        async with self.cli.lock:
            actor = await self.cli.run("whoami")
            data = await self._preview(args)
            if args[0] == "self":
                # Resolve titles to stable IDs before saving the command.
                args = tuple(a for a in args if not a.startswith("--rock="))
                args += tuple("--rock=" + pick for pick in data["picks"])
            now = time.monotonic()
            self.drafts = {k: v for k, v in self.drafts.items() if v.expires > now}
            if len(self.drafts) >= 40:
                self.drafts.pop(next(iter(self.drafts)))
            key = "d_" + secrets.token_urlsafe(24)
            self.drafts[key] = Draft(now + 600, actor["id"], args, data)
            return {
                "draft_id": key,
                "expires_in_seconds": 600,
                "account": actor["name"],
                "operation": " ".join(args[:2]) if args[0] == "feedback" else args[0],
                "preview": data,
            }

    async def submit(self, draft_id, confirmed):
        if confirmed is not True:
            raise ToolError("须先展示预览并取得本人明确同意。")
        async with self.cli.lock:
            draft = self.drafts.pop(draft_id, None)
            if not draft or draft.expires <= time.monotonic():
                raise ToolError("草稿无效、已使用或已过期。请重新预览。")
            actor = await self.cli.run("whoami")
            if actor["id"] != draft.actor:
                raise ToolError("账号已改变，请重新预览。")
            args = draft.args
            current = await self._preview(args)
            if current != draft.preview or draft.expires <= time.monotonic():
                raise ToolError("预览内容、周次或版本已改变，或草稿已过期。请重新预览。")
            if args[0] == "feedback":
                args = (args[0], f"--version={current['version']}", *args[1:])
            return await self.cli.run(*args, submit=True)

    async def login(self):
        async with self.cli.lock:
            if self.login_task and not self.login_task.done():
                return self.login_state
            try:
                await self.cli.run("whoami")
                self.login_state = {"state": "connected"}
                return self.login_state
            except SignedOut:
                pass
            process = await self.cli.start("login", "--headless")
            self.drafts.clear()
            self.login_state = {"state": "starting"}
            self.login_task = asyncio.create_task(self._login(process))
            return self.login_state

    async def _login(self, process):
        # CLI 1.1.0 writes each human verification code immediately before its HTTPS URL.
        previous = ""
        try:
            async with asyncio.timeout(1200):
                async for raw in process.stderr:
                    line = raw.decode(errors="replace").strip()
                    if line.startswith("https://") and previous and len(previous) <= 64:
                        self.login_state = {"state": "verify", "url": line, "code": previous}
                    previous = line
                ok = await process.wait() == 0
        except (TimeoutError, OSError, ValueError):
            ok = False
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.login_state = {"state": "connected" if ok else "failed"}

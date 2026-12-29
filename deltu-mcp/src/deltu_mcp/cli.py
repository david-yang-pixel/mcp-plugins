"""Run only the selected Deltu CLI. The CLI owns credentials and renewal."""

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import tarfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp.server.mcpserver.exceptions import ToolError

# Official private CLI 1.1.0. Never extract arbitrary archive paths.
SHA256 = "79670bc5d05d2e47477655c6ca1eda7a4ec74b7b7fed55b1fa5749d20831e4ed"


@contextmanager
def command():
    encoded = os.environ.pop("DELTU_CLI_TGZ_B64", "")
    if not encoded:
        yield (os.getenv("DELTU_BIN", "deltu"),)
        return
    archive = base64.b64decode(encoded.strip(), validate=True)
    if hashlib.sha256(archive).hexdigest() != SHA256:
        raise ValueError("Deltu CLI 1.1.0 package checksum mismatch")
    with TemporaryDirectory(prefix="deltu-") as directory:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for name in ("access.mjs", "deltu.mjs"):
                with tar.extractfile("package/" + name) as source:
                    (Path(directory) / name).write_bytes(source.read())
        yield ("node", str(Path(directory) / "deltu.mjs"))


class SignedOut(ToolError):
    pass


def account_id(me) -> str | None:
    """Use the same exact ID for the allowlist, stored grants and later CLI checks."""
    value = me.get("id") if isinstance(me, dict) else None
    # The Node CLI parses JSON numbers as JavaScript Numbers. Reject rounded IDs
    # and booleans rather than binding a grant to a different account.
    if type(value) is int and abs(value) < 2**53:
        return str(value)
    if not isinstance(value, str) or not value or not value.isprintable():
        return None
    # Commas and whitespace delimit separate entries in MCP_ALLOWED_USER_IDS.
    if "," in value or any(ch.isspace() for ch in value):
        return None
    return value


class CLI:
    def __init__(self, prefix, timeout=90, *, config_dir=None, on_signed_out=None, expected_id=None):
        self.config_dir = config_dir
        self.expected_id = expected_id
        self.on_signed_out = on_signed_out
        self.prefix = prefix
        self.timeout = timeout
        self.lock = asyncio.Lock()

    @property
    def installed(self):
        return shutil.which(self.prefix[0]) is not None

    async def start(self, *args):
        if not self.installed:
            raise ToolError("Deltu CLI 未安装，请配置 DELTU_BIN 或提供 CLI 安装包。")
        env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "LANG", "DELTU_CONFIG_DIR", "NODE_EXTRA_CA_CERTS")
            if k in os.environ
        }
        if self.config_dir is not None:
            env["DELTU_CONFIG_DIR"] = env["HOME"] = str(self.config_dir)
        return await asyncio.create_subprocess_exec(
            *self.prefix,
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def run(self, *args, preview=False, submit=False):
        if submit and preview:
            raise ValueError("Cannot submit a preview")
        flags = ("--json", "--yes") if submit else ("--json",)
        # Place flags before all positionals. Free text options always use --key=value.
        process = await self.start(*flags, *args)
        check = {"self": "week", "evaluate": "reports", "feedback": "feedback"}.get(args[0])
        uncertain = f"提交结果不确定，禁止自动重试。先用 deltu_{check} 核对是否已生效。"
        try:
            async with asyncio.timeout(self.timeout):
                out, err = await process.communicate()
        except TimeoutError:
            raise ToolError(uncertain if submit else "Deltu CLI 超时。") from None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        code = process.returncode
        if code == 3:
            if self.on_signed_out:
                self.on_signed_out()
                raise SignedOut("Deltu 登录失效，请重新连接 MCP 并授权。")
            raise SignedOut("Deltu 未登录或授权已过期，请使用 deltu_login 或在终端运行 deltu login。")
        if code == 4 or (submit and code not in (0, 1)):
            raise ToolError(uncertain)
        if code == 1:
            try:
                message = json.loads(err)["error"]
            except (ValueError, KeyError, TypeError):
                raise ToolError(uncertain if submit else "Deltu CLI 命令失败。") from None
            raise ToolError(str(message)[:1000])
        try:
            data = json.loads(out)
        except ValueError:
            raise ToolError(uncertain if submit else "Deltu CLI 返回了无效 JSON。") from None
        if code != (2 if preview else 0) or (preview and data.get("preview") is not True):
            raise ToolError("Deltu CLI 返回了意外的退出码或预览。")
        if args[0] == "whoami" and self.expected_id is not None and account_id(data) != self.expected_id:
            if self.on_signed_out:
                self.on_signed_out()
            raise SignedOut("登录身份与授权不一致，请重新连接。")
        return data

"""A fake SigNoz query_range endpoint on a real socket, with switchable failure modes.

Importable from tests, or run on its own:

    python tests/fake_signoz.py PORT MODE_FILE

In standalone mode every request reads its mode from MODE_FILE (missing or empty
means "ok"), so the mode can be switched while a real signoz-mcp talks to it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

PROBE_SQL = "SELECT 1 AS ok"
MODES = ("ok", "hang", "slow", "redirect", "gateway_timeout", "bad_gateway", "query_error")

_OK_BODY = json.dumps({"data": {"result": [{"list": [{"data": {"ok": 1}}]}]}})
_QUERY_ERROR_BODY = json.dumps(
    {"status": "error", "errorType": "internal", "error": "Memory limit exceeded"},
)
_REASONS = {
    200: "OK", 302: "Found", 404: "Not Found", 500: "Internal Server Error",
    502: "Bad Gateway", 504: "Gateway Timeout",
}


def _html(title: str) -> str:
    return f"<html><head><title>{title}</title></head><body><h1>{title}</h1></body></html>"


class FakeSigNoz:
    def __init__(
        self, mode: str = "ok", *, probe_mode: str | None = None, slow_seconds: float = 0.5,
        mode_file: Path | None = None,
    ) -> None:
        self.mode = mode
        self.probe_mode = probe_mode
        self.slow_seconds = slow_seconds
        self.mode_file = mode_file
        self.requests: list[dict[str, Any]] = []
        self.dropped = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    async def start(self, port: int = 0) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self._port = self._server.sockets[0].getsockname()[1]
        return self._port

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        # wait_closed() waits for open connections, including hanging ones.
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()
        self._server = None

    def _current_mode(self, sql: str) -> str:
        if self.mode_file is not None:
            try:
                mode = self.mode_file.read_text().strip()
            except OSError:
                mode = ""
            return mode or "ok"
        if sql == PROBE_SQL and self.probe_mode is not None:
            return self.probe_mode
        return self.mode

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            # One connection carries several requests when the client keeps it alive.
            while await self._serve_one(reader, writer):
                pass
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _serve_one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        request_line = await reader.readline()
        if not request_line:
            return False  # The client closed an idle connection.
        headers: dict[str, str] = {}
        while True:
            line = await reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        path = request_line.decode("latin-1").split(" ")[1] if b" " in request_line else ""
        if not path.startswith("/api/v4/query_range"):
            await self._write(writer, 404, "application/json", '{"error":"not found"}')
            return True

        sql = _sql(body)
        self.requests.append({"headers": headers, "sql": sql})
        mode = self._current_mode(sql)
        delay = {"hang": None, "slow": self.slow_seconds}.get(mode, 0.0)
        if delay != 0.0 and not await self._wait_unless_dropped(reader, delay):
            self.dropped += 1
            return False

        if mode in ("ok", "slow", "hang"):
            await self._write(writer, 200, "application/json", _OK_BODY)
        elif mode == "redirect":
            await self._write(
                writer, 302, "text/html", _html("Redirecting to Cloudflare Access"),
                extra={"Location": "https://signoz.cloudflareaccess.com/cdn-cgi/access/login"},
            )
        elif mode == "gateway_timeout":
            await self._write(writer, 504, "text/html", _html("504 Gateway Time-out"))
        elif mode == "bad_gateway":
            await self._write(writer, 502, "text/html", _html("502 Bad Gateway"))
        elif mode == "query_error":
            await self._write(writer, 500, "application/json", _QUERY_ERROR_BODY)
        else:
            raise ValueError(f"unknown fake SigNoz mode: {mode}")
        return True

    @staticmethod
    async def _wait_unless_dropped(reader: asyncio.StreamReader, delay: float | None) -> bool:
        """Wait `delay` seconds (forever if None); False if the client closes first."""
        eof = asyncio.ensure_future(reader.read(1))
        try:
            done, _ = await asyncio.wait({eof}, timeout=delay)
        finally:
            if not eof.done():
                eof.cancel()
                await asyncio.gather(eof, return_exceptions=True)
        # Clients send nothing while waiting for a response, so any read ends in EOF.
        return not done

    @staticmethod
    async def _write(
        writer: asyncio.StreamWriter, status: int, content_type: str, body: str,
        *, extra: dict[str, str] | None = None,
    ) -> None:
        data = body.encode()
        lines = [
            f"HTTP/1.1 {status} {_REASONS.get(status, 'Unknown')}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(data)}",
            *(f"{name}: {value}" for name, value in (extra or {}).items()),
        ]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + data)
        await writer.drain()


def _sql(body: bytes) -> str:
    try:
        return json.loads(body)["compositeQuery"]["chQueries"]["A"]["query"]
    except (ValueError, KeyError, TypeError):
        return ""


async def _main(port: int, mode_file: Path) -> None:
    fake = FakeSigNoz(mode_file=mode_file)
    await fake.start(port)
    print(f"fake SigNoz listening on {fake.url}; mode file {mode_file}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python tests/fake_signoz.py PORT MODE_FILE")
    try:
        asyncio.run(_main(int(sys.argv[1]), Path(sys.argv[2])))
    except KeyboardInterrupt:
        pass

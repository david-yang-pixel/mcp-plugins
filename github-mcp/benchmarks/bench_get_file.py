"""Offline github_get_file benchmark with GitHub Contents API-shaped mock responses."""
import asyncio
import base64
import hashlib
import json
import statistics
import time
from types import SimpleNamespace

import httpx

from github_mcp import github_http, mcp, tools


async def run(lines: int) -> None:
    raw = "".join(f"    'workflow-{i:05d}': '步骤 {i:05d} / status: pending',\n" for i in range(lines)).encode()
    body = json.dumps({
        "type": "file", "path": "steps.py", "sha": "b" * 40, "size": len(raw),
        "encoding": "base64", "content": base64.encodebytes(raw).decode(),
    }).encode()
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)  # Yield to other readers without adding network delay.
        return httpx.Response(200, content=body)

    settings = SimpleNamespace(github_token="synthetic", github_timeout_seconds=5)

    async def read(i):
        first = 1 + (i * 163) % (lines - 30)
        args = {"repo": "example/repo", "path": "steps.py", "ref": "a" * 40,
                "start_line": first, "end_line": first + 29}
        result = await tools.handle("github_get_file", args, settings)
        assert result["success"] and result["data"]["total_lines"] == lines
        return json.dumps(mcp.tool_result(i, result), ensure_ascii=False).encode()

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), trust_env=False) as client:
        state = github_http.GitHubHTTP(client)
        with github_http.use(state):
            start = time.perf_counter()
            pages = await asyncio.gather(*(read(i) for i in range(12)))
            burst_ms = (time.perf_counter() - start) * 1000
            durations = []
            for i in range(12, 92):
                start = time.perf_counter()
                pages.append(await read(i))
                durations.append(time.perf_counter() - start)
    print(json.dumps({
        "file_bytes": len(raw), "upstream_gets": calls, "cold_batch_12_ms": round(burst_ms, 3),
        "hot_p50_ms": round(statistics.median(durations) * 1000, 4),
        "hot_p95_ms": round(sorted(durations)[75] * 1000, 4),
        "hot_reads_per_sec": round(len(durations) / sum(durations), 1),
        "cache_bytes": state.response_bytes,
        "checksum": hashlib.sha256(b"".join(pages)).hexdigest()[:16],
    }))


if __name__ == "__main__":
    for count in (1200, 16000):
        asyncio.run(run(count))

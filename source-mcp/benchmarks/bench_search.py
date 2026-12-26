"""Run with uv run --locked python benchmarks/bench_search.py. Uses local Git only."""
import asyncio
import hashlib
import json
import statistics
import subprocess
import tempfile
import time
import tracemalloc
from pathlib import Path

from source_mcp import git_ops
from source_mcp.settings import Settings


def fixture(base):
    path = base / "sample"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for i in range(400):
        (path / f"part{i:03}.txt").write_text("".join(f"needle {i}-{j}\n" for j in range(120)))
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@example.org",
                    "commit", "-qm", "fixture"], cwd=path, check=True)
    return Settings.model_construct(repos="sample", repos_base_dir=str(base))


async def run(settings):
    async def query(offset, context=0):
        return await git_ops.search_source(repo="sample", ref="HEAD", pattern="needle",
            glob=None, limit=30, settings=settings, offset=offset, context=context, include_matches=True)

    start = time.perf_counter()
    first = await query(0)
    cold = time.perf_counter() - start
    assert first["total_matches"] == 48000 and first["total_exact"]
    digest = hashlib.sha256()
    samples = []
    for offset in [0, 24000, 47970] * 5:
        start = time.perf_counter()
        page = await query(offset)
        samples.append((time.perf_counter() - start) * 1000)
        digest.update(json.dumps(page["matches"], sort_keys=True).encode())
    context = await query(119, 2)
    digest.update(context["output"].encode())
    git_ops._SEARCH_CACHE.clear()
    git_ops._SEARCH_CACHE_SIZES.clear()
    git_ops._SEARCH_CACHE_SIZE = 0
    tracemalloc.start()
    await query(0)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print("first page ms", round(cold * 1000, 2), "cached median ms",
          round(statistics.median(samples), 2), "peak Python MiB", round(peak / 2**20, 2),
          "checksum", digest.hexdigest()[:16])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(run(fixture(Path(folder))))

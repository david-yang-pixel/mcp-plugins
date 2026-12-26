"""Run with uv run --locked python benchmarks/bench_search.py. No live network."""
import asyncio
import gc
import hashlib
import json
import statistics
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from docs_tool_service import cache, tools
from docs_tool_service.settings import Settings


def benchmark_index():
    docs = [
        tools.Document(
            title=f"Guide {i}", url=f"https://docs.dify.ai/en/{i}",
            content=" ".join(f"word{j}" for j in range(i, i + 300))
            + f"\n## Workflow {i}\nConfiguration: API timeout {i}. 语言模型应用开发 設定方法",
            source=tools.COMMUNITY_SOURCE,
        )
        for i in range(600)
    ]
    gc.collect()
    tracemalloc.start()
    corpus = tools._build_corpus(docs)
    gc.collect()
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    timings = []
    digest = hashlib.sha256()
    for _ in range(12):
        for query in ("word305", "workflow api", "语言模型", "設定方法", "missing", "word4"):
            start = time.perf_counter()
            results, count = tools._search_corpora([corpus], query=query, limit=5, edition="all")
            timings.append((time.perf_counter() - start) * 1000)
            digest.update(json.dumps([count, [r.as_dict() for r in results]], sort_keys=True).encode())
    print("index MiB retained/peak", round(retained / 2**20, 2), round(peak / 2**20, 2),
          "query ms median/p95", round(statistics.median(timings), 3),
          round(sorted(timings)[68], 3), "checksum", digest.hexdigest()[:16])


async def benchmark_idle():
    # Advance cache time only. Simulate the same 200 ms load on both revisions.
    clock = SimpleNamespace(now=0)
    cache_clock = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now)
    loads = 0

    async def load(source, settings):
        nonlocal loads
        loads += 1
        await asyncio.sleep(0.2)
        return tools._build_corpus([tools.Document("Guide", "https://docs.dify.ai/en/guide", "hello", source, language="en")])

    settings = Settings.model_construct(docs_prewarm=True)
    with (
        patch.object(cache, "time", cache_clock),
        patch.object(tools, "_refresh_docs_corpus", load),
        patch.object(tools, "_load_site_urls", AsyncMock(return_value=([], 0))),
        patch.object(tools, "CACHE_SWEEP_SECONDS", 0.05),
    ):
        async with tools.content_lifespan(settings) as state:
            with tools.use_content_state(state):
                await asyncio.gather(*(tools._load_docs_corpus(source, settings) for source in tools.DOCS_FULL_URLS))
                clock.now = 21600
                # Allow the real service's maintenance loop to run during idle time.
                await asyncio.sleep(0.4)
                clock.now = 28800
                start = time.perf_counter()
                data = await tools._docs_search({"source": "auto", "query": "hello"}, settings)
                elapsed = (time.perf_counter() - start) * 1000
                assert data["results"]
                print("after 8h idle ms", round(elapsed, 2), "loads", loads)


if __name__ == "__main__":
    benchmark_index()
    asyncio.run(benchmark_idle())

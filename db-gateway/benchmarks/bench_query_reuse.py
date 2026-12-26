"""Benchmark POST /mcp on a temporary loopback PostgreSQL server.

Set DB_GATEWAY_TEST_PG=127.0.0.1:port:postgres and, if needed, PGPASSFILE.
Select the source revision with PYTHONPATH. No Teleport or external DB access.
--cold models a fresh process, with a delay on every physical connection.
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from db_gateway import app, core, maintenance, pg_pool, teleport_session
from db_gateway.config import AppConfig
from db_gateway.log import setup_logging


SQL = "SELECT 42 AS sample"
REPEATS = 20


async def measure(root: Path, port: int, generation: int, delay_ms: int, opt_in: bool,
                  connect_ms: int = 0) -> None:
    cfg = AppConfig(
        db_gateway={"api_key": "local-benchmark", "audit_log_dir": str(root)},
        postgres={
            "host": "127.0.0.1", "user": "postgres", "db_prod": "postgres", "driver": "pool",
            "port_prod": port, "teleport_db_prod": "local-test", "tunnel_port_prod": port,
        },
    )
    prewarm = bool(connect_ms and hasattr(cfg.postgres, "pool_prewarm_prod"))
    if prewarm:
        cfg.postgres.pool_prewarm_prod = True
    snapshot = teleport_session.SessionSnapshot(generation, root, None, ("local-test",))
    executions = 0
    connections = 0
    background_ms = 0.0
    configure = pg_pool.MANAGER._configure
    run_pool_query = core.run_pool_query

    async def on_connect(conn):
        nonlocal connections
        connections += 1
        if connect_ms:
            await asyncio.sleep(connect_ms / 1000)
        await configure(conn)

    async def tunnel(*args):
        return port

    async def timed_query(**kwargs):
        nonlocal executions
        executions += 1
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000)
        return await run_pool_query(**kwargs)

    # Mount the real MCP handler without starting background Teleport maintenance.
    server = web.Application()
    server[app.APP_CONFIG_KEY] = cfg
    server.router.add_post("/mcp", app.handle_mcp_post)
    arguments = {"database": "prod", "sql": SQL}
    if opt_in:
        arguments["max_age_ms"] = 10_000
    params = {"name": "db_gateway_query", "arguments": arguments}
    timings, hits = [], []
    with (
        patch.object(core, "ensure_tunnel", tunnel),
        patch.object(teleport_session.SESSION, "current", lambda: snapshot),
        patch.object(core, "run_pool_query", timed_query),
        patch.object(pg_pool.MANAGER, "_configure", on_connect),
    ):
        if prewarm:
            worker = maintenance.Maintenance(cfg)
            start = time.perf_counter()
            await worker.tick()
            await worker._prewarm_task
            background_ms = (time.perf_counter() - start) * 1000
            assert connections == 1 and executions == 0
        async with TestClient(TestServer(server)) as client:
            for i in range(REPEATS + 1):
                body = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params}
                start = time.perf_counter()
                async with client.post("/mcp", json=body, headers={"X-API-Key": cfg.db_gateway.api_key}) as response:
                    response.raise_for_status()
                    raw = await response.read()
                timings.append((time.perf_counter() - start) * 1000)
                result = json.loads(raw)["result"]
                payload = json.loads(result["content"][0]["text"])
                assert not result["isError"] and payload["success"]
                timing = payload["timing_ms"]
                hits.append(timing.get("cache_hit", 0))
                if hits[-1]:
                    assert opt_in and 0 <= timing["cache_age_ms"] <= arguments["max_age_ms"]
                # Compare the data and pagination independently of timing and cache metadata.
                page = {k: payload[k] for k in (
                    "format", "csv", "columns", "row_count", "total_rows", "offset", "limit",
                    "has_more", "next_offset", "truncated", "truncated_by_bytes",
                )}
                if i == 0:
                    assert executions == 1 and page["csv"] == "sample\n42\n"
                    first = page
                assert page == first

    audit = [json.loads(line) for line in (root / "db_gateway_audit.log").read_text().splitlines()]
    assert len(audit) == REPEATS + 1 and all(item["sql"] == SQL and item["status"] == "OK" for item in audit)
    assert [item["timing_ms"].get("cache_hit", 0) for item in audit] == hits
    assert executions + sum(hits) == len(audit)
    assert connections == 1
    warm = timings[1:]
    print(json.dumps({
        "source": core.__file__, "added_delay_ms": delay_ms, "mode": "opt-in" if opt_in else "default",
        "added_connect_ms": connect_ms, "background_ms": round(background_ms, 3), "connections": connections,
        "repeats": REPEATS, "first_ms": round(timings[0], 3),
        "repeat_p50_ms": round(statistics.median(warm), 3),
        "repeat_p95_ms": round(sorted(warm)[math.ceil(REPEATS * .95) - 1], 3),
        "executions": executions, "cache_hits": sum(hits), "audit_count": len(audit),
        "audit_statuses": Counter(item["status"] for item in audit),
        "page_sha256": hashlib.sha256(json.dumps(first, sort_keys=True).encode()).hexdigest(),
    }), flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cold", action="store_true")
    args = parser.parse_args()
    setup_logging(log_level="ERROR")
    parts = os.environ.get("DB_GATEWAY_TEST_PG", "").split(":")
    if len(parts) != 3 or parts[0] != "127.0.0.1" or parts[2] != "postgres" or not parts[1].isdigit():
        raise SystemExit("Set DB_GATEWAY_TEST_PG=127.0.0.1:port:postgres for a temporary local database")
    port = int(parts[1])
    if not 1 <= port <= 65535:
        raise SystemExit("Invalid PostgreSQL port")
    cases = [(188, False)] if args.cold else [(0, False), (0, True), (188, False), (188, True)]
    for generation, (delay, opt_in) in enumerate(cases, 1):
        with TemporaryDirectory() as root:
            try:
                await measure(Path(root), port, generation, delay, opt_in, 2829 if args.cold else 0)
            finally:
                await pg_pool.MANAGER.close_all()


if __name__ == "__main__":
    asyncio.run(main())

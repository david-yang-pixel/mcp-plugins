"""Offline Service.help benchmark. Use PYTHONPATH to select the source tree."""
import argparse
import asyncio
import json
import math
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from difyctl_mcp import service
from difyctl_mcp.runner import Runner
from difyctl_mcp.settings import Settings
from difyctl_mcp.store import Store


async def benchmark(root: Path, rounds: int, op: str) -> None:
    settings = Settings(data_dir=root)
    settings.home_dir.mkdir()
    cli = root / "fake-difyctl"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "tests" / "fake_difyctl.py", cli)
    cli.chmod(0o700)
    runner = Runner(str(cli), settings.home_dir, environ={"PATH": str(Path(sys.executable).parent)})
    store = Store(settings.database)
    api = service.Service(settings, store, runner)
    token = SimpleNamespace(subject="benchmark", client_id="offline", scopes=["difyctl:read"])
    store.adopt_session(token.subject, "user@example.invalid", str(root / "config"), int(time.time()) + 7 * 86400)
    log = settings.home_dir / "fake-log.jsonl"
    reference = await api.help(token, op)
    assert reference["outcome"] == "success"
    if op == "get.console_app":
        assert reference["result"]["op"] == op
    else:
        assert reference["result"]["entries"]

    async def request():
        started = time.perf_counter()
        reply = await api.help(token, op)
        elapsed = time.perf_counter() - started
        assert reply == reference
        return elapsed

    print(json.dumps({"source": service.__file__, "python": sys.version.split()[0], "operation": op}))
    for case, concurrency in (("cold", 1), ("warm", 1), ("cold_burst", 4)):
        before = len(log.read_text().splitlines())
        samples = []
        started = time.perf_counter()
        for _ in range(rounds):
            if case != "warm":
                api.clear_descriptors(token.subject)
            if concurrency == 1:
                samples.append(await request())
            else:
                samples.extend(await asyncio.gather(*(request() for _ in range(concurrency))))
        wall_time = time.perf_counter() - started
        print(json.dumps({"case": case, "requests": len(samples),
                          "processes": len(log.read_text().splitlines()) - before,
                          "p50_ms": round(statistics.median(samples) * 1000, 3),
                          "p95_ms": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1] * 1000, 3),
                          "requests_per_second": round(len(samples) / wall_time, 1)}))
    store.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--query", choices=["get.console_app", "console_app"], default="get.console_app")
    options = parser.parse_args()
    if options.rounds <= 0:
        parser.error("--rounds must be positive")
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(benchmark(Path(directory), options.rounds, options.query))

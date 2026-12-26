"""Opt-in loopback benchmark using the Live fixture and the test CLI subprocess."""
import hashlib
import json
import statistics
import time

from conftest import calls
from difyctl_mcp import service


def test_help_http(live):
    _, tokens = live.tokens(scope="difyctl:read")
    token = tokens["access_token"]
    print("source", service.__file__)
    for query in ("get.console_app", "console_app", ""):
        samples = []
        before = len(calls(live.settings))
        for i in range(22):
            start = time.perf_counter()
            response = live.call(token, "difyctl_help", {"query": query})
            duration = time.perf_counter() - start
            assert response["outcome"] == "success"
            if i == 0:
                first = duration
                reference = response
            assert response == reference
            if i >= 2:
                samples.append(duration)
        print(json.dumps({
            "query": query or "overview",
            "processes": len(calls(live.settings)) - before,
            "first_ms": round(first * 1000, 2),
            "p50_ms": round(statistics.median(samples) * 1000, 3),
            "p95_ms": round(sorted(samples)[18] * 1000, 3),
            "requests_per_second": round(len(samples) / sum(samples), 1),
            "checksum": hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()[:16],
        }))

"""Offline FilterLogEvents page counts, including all tool-level continuations."""
import argparse
import asyncio
import hashlib
import json
import time
from unittest.mock import patch

from db_gateway import lambda_logs
from db_gateway.config import AppConfig


async def measure(rows: int, every: int, limit: int, page_delay_ms: int) -> None:
    start = 1795775460000
    events = [
        {"timestamp": start + i, "eventId": str(i), "logStreamName": "example",
         "message": "trace request-abc" if i % every == 0 else "other"}
        for i in range(1, rows + 1)
    ]

    class Logs:
        calls = 0
        scanned = 0

        def filter_log_events(self, **params):
            if page_delay_ms:
                time.sleep(page_delay_ms / 1000)
            self.calls += 1
            offset = int(params.get("nextToken", 0))
            end = min(offset + params["limit"], rows)
            self.scanned += end - offset
            return {"events": events[offset:end], "nextToken": str(end) if end < rows else None}

    logs = Logs()
    cfg = AppConfig()
    results = []
    token = None
    first_pages = None
    requests = 0
    with (
        patch.object(lambda_logs, "get_logs_client", return_value=logs),
        patch.object(lambda_logs, "audit_log"),
        patch.object(lambda_logs, "logger"),
    ):
        started = time.perf_counter()
        while True:
            response = await lambda_logs.execute_plugin_lambda_logs(
                cfg=cfg, function_name="example", start_time=start, end_time=start + rows + 1,
                request_id="request-abc", limit=limit, next_token=token,
            )
            assert response["success"] and response["event_count"] <= limit
            requests += 1
            if first_pages is None:
                first_pages = logs.calls
            results.extend(response["events"])
            if response["complete"]:
                assert response["next_token"] is None
                break
            assert response["next_token"] and requests <= rows
            token = response["next_token"]
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert [e["event_id"] for e in results] == [str(i) for i in range(every, rows + 1, every)]
    print(json.dumps({
        "rows": rows, "match_every": every, "limit": limit, "first_pages": first_pages,
        "page_delay_ms": page_delay_ms, "elapsed_ms": round(elapsed_ms, 3),
        "all_pages": logs.calls, "rows_with_replays": logs.scanned, "tool_calls": requests,
        "matches": len(results), "checksum": hashlib.sha256(json.dumps(results).encode()).hexdigest()[:16],
    }))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page-delay-ms", type=int, default=0, choices=range(0, 21))
    args = parser.parse_args()
    for scenario in ((100, 1, 5), (500, 100, 5), (1200, 100, 5), (500, 100, 1000)):
        await measure(*scenario, args.page_delay_ms)


if __name__ == "__main__":
    asyncio.run(main())

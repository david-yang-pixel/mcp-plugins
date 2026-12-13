from __future__ import annotations

import asyncio
import logging

from signoz_mcp.deadline import Deadline
from signoz_mcp.scheduler import QueryScheduler
from signoz_mcp.upstream import UpstreamState


class Jobs:
    """Jobs that block on a per-name gate and record their start order and timeout."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.timeouts: dict[str, float] = {}
        self.gates: dict[str, asyncio.Event] = {}

    def job(self, name: str):
        gate = self.gates.setdefault(name, asyncio.Event())

        async def run(timeout: float) -> dict:
            self.started.append(name)
            self.timeouts[name] = timeout
            await gate.wait()
            return {"success": True, "name": name}

        return run

    def release(self, name: str) -> None:
        self.gates.setdefault(name, asyncio.Event()).set()


def submit(scheduler: QueryScheduler, jobs: Jobs, name: str, seconds: float = 30.0,
           query_timeout: float = 90.0) -> asyncio.Task:
    return asyncio.create_task(
        scheduler.run(jobs.job(name), Deadline(seconds), query_timeout=query_timeout)
    )


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_runs_up_to_max_running_and_queues_the_rest_in_order():
    scheduler = QueryScheduler(max_running=2, queue_limit=8, min_start_seconds=0)
    jobs = Jobs()
    tasks = {name: submit(scheduler, jobs, name) for name in "abcde"}
    await settle()
    assert scheduler.running == 2 and scheduler.queued == 3
    assert jobs.started == ["a", "b"]

    for name in "abcde":
        jobs.release(name)
        assert (await tasks[name]) == {"success": True, "name": name}
        await settle()

    assert jobs.started == ["a", "b", "c", "d", "e"]
    assert scheduler.running == 0 and scheduler.queued == 0


async def test_job_timeout_is_the_smaller_of_the_query_cap_and_the_remaining_budget():
    scheduler = QueryScheduler(max_running=2, queue_limit=8, min_start_seconds=0)
    jobs = Jobs()
    jobs.release("short")
    jobs.release("long")
    await submit(scheduler, jobs, "short", seconds=5, query_timeout=90)
    await submit(scheduler, jobs, "long", seconds=500, query_timeout=90)
    assert 4.5 < jobs.timeouts["short"] <= 5
    assert jobs.timeouts["long"] == 90


async def test_full_queue_is_rejected_immediately_with_sz_busy(caplog):
    scheduler = QueryScheduler(max_running=1, queue_limit=1, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    second = submit(scheduler, jobs, "b")
    await settle()

    with caplog.at_level(logging.WARNING, logger="signoz_mcp.runtime"):
        result = await asyncio.wait_for(
            scheduler.run(jobs.job("c"), Deadline(30), query_timeout=90), 0.1,
        )
        again = await scheduler.run(jobs.job("d"), Deadline(30), query_timeout=90)

    assert result == {
        "success": False,
        "code": "SZ_BUSY",
        "error": "signoz-mcp is busy: 1 queries running, 1 waiting; retry shortly",
    }
    assert again["code"] == "SZ_BUSY"
    assert scheduler.busy_rejections == 2
    busy_lines = [r for r in caplog.records if r.name == "signoz_mcp.runtime"]
    assert len(busy_lines) == 1  # rate limited to one line per 10 seconds
    assert "c" not in jobs.started

    jobs.release("a")
    jobs.release("b")
    await asyncio.gather(first, second)
    assert scheduler.running == 0


async def test_queue_limit_zero_rejects_as_soon_as_all_slots_are_busy():
    scheduler = QueryScheduler(max_running=1, queue_limit=0, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    await settle()
    result = await scheduler.run(jobs.job("b"), Deadline(30), query_timeout=90)
    assert result["code"] == "SZ_BUSY"
    assert scheduler.queued == 0 and "b" not in jobs.started

    jobs.release("a")
    await first
    assert scheduler.running == 0


async def test_waiting_until_the_deadline_returns_total_timeout():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    await settle()

    result = await scheduler.run(jobs.job("b"), Deadline(0.2), query_timeout=90)
    assert result["code"] == "SZ_TOTAL_TIMEOUT"
    assert scheduler.queued == 0
    assert "b" not in jobs.started

    jobs.release("a")
    await first
    assert scheduler.running == 0


async def test_queue_wait_is_charged_to_the_deadline():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    await settle()
    deadline = Deadline(5)
    jobs.release("b")
    waiting = asyncio.create_task(scheduler.run(jobs.job("b"), deadline, query_timeout=90))
    await asyncio.sleep(0.2)
    jobs.release("a")
    await first
    assert (await waiting)["success"] is True

    assert 0.15 < deadline.queue_seconds < 0.5
    assert jobs.timeouts["b"] < deadline.seconds - 0.15


async def test_does_not_start_a_query_with_less_than_min_start_left():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=1.0)
    jobs = Jobs()
    result = await scheduler.run(jobs.job("a"), Deadline(0.5), query_timeout=90)
    assert result == {
        "success": False, "code": "SZ_TOTAL_TIMEOUT", "error": "No time left to query SigNoz",
    }
    assert jobs.started == [] and scheduler.running == 0


async def test_cancelled_waiter_leaves_the_queue_without_leaking_a_slot():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    cancelled = submit(scheduler, jobs, "b")
    last = submit(scheduler, jobs, "c")
    await settle()
    assert scheduler.queued == 2

    cancelled.cancel()
    await settle()
    assert cancelled.cancelled()
    assert scheduler.queued == 1

    jobs.release("a")
    await first
    await settle()
    assert jobs.started == ["a", "c"]
    jobs.release("c")
    await last
    assert scheduler.running == 0 and scheduler.queued == 0


async def test_cancelling_a_waiter_as_its_slot_is_granted_passes_the_slot_on():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=0)
    jobs = Jobs()
    first = submit(scheduler, jobs, "a")
    head = submit(scheduler, jobs, "b")
    second = submit(scheduler, jobs, "c")
    await settle()

    # The slot is handed to "b" when "a" finishes; cancel "b" in the same loop
    # iteration, before it gets to run.
    first.add_done_callback(lambda _: head.cancel())
    jobs.release("a")
    await first
    await settle()
    assert head.cancelled()
    assert jobs.started == ["a", "c"]

    jobs.release("c")
    await second
    assert scheduler.running == 0 and scheduler.queued == 0


async def test_cancelled_running_job_releases_its_slot():
    scheduler = QueryScheduler(max_running=1, queue_limit=4, min_start_seconds=0)
    jobs = Jobs()
    task = submit(scheduler, jobs, "a")
    await settle()
    assert scheduler.running == 1
    task.cancel()
    await settle()
    assert task.cancelled()
    assert scheduler.running == 0


async def test_open_breaker_rejects_new_and_waiting_queries_but_not_running_ones():
    state = UpstreamState()
    scheduler = QueryScheduler(max_running=1, queue_limit=4, state=state, min_start_seconds=0)
    jobs = Jobs()
    running = submit(scheduler, jobs, "a")
    waiting = submit(scheduler, jobs, "b")
    await settle()

    for _ in range(3):
        state.record_query("unreachable")
    assert state.breaker_open

    waited = await asyncio.wait_for(waiting, 0.1)
    assert waited == {
        "success": False, "code": "SZ_UNAVAILABLE", "error": state.unavailable_error(),
    }
    fresh = await scheduler.run(jobs.job("c"), Deadline(30), query_timeout=90)
    assert fresh["code"] == "SZ_UNAVAILABLE"
    assert jobs.started == ["a"]

    jobs.release("a")
    assert (await running) == {"success": True, "name": "a"}
    assert scheduler.running == 0 and scheduler.queued == 0

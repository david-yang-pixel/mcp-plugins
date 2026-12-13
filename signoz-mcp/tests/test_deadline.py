import pytest

from signoz_mcp.deadline import RETRY_BACKOFF_SECONDS, Deadline, retry_once


def test_deadline_counts_down_and_never_goes_negative():
    now = [100.0]
    d = Deadline(10, clock=lambda: now[0])
    assert (d.seconds, d.remaining, d.expired, d.queue_seconds) == (10, 10, False, 0.0)
    now[0] = 104
    assert (d.remaining, d.timeout(90), d.timeout(2)) == (6, 6, 2)
    now[0] = 111
    assert (d.remaining, d.expired, d.timeout(90)) == (0, True, 0)


def _attempt_factory(results):
    calls = []

    async def attempt():
        calls.append(1)
        return results[min(len(calls), len(results)) - 1]

    return attempt, calls


async def test_retry_once_retries_a_retryable_failure_when_time_remains():
    attempt, calls = _attempt_factory([{"success": False, "retryable": True}, {"success": True}])
    result = await retry_once(attempt, Deadline(5))
    assert result == {"success": True} and len(calls) == 2


@pytest.mark.parametrize(("first", "budget"), [
    ({"success": False, "code": "SZ_BUSY"}, 5),       # not retryable
    ({"success": False, "retryable": True}, 0.05),    # no time left for the backoff
])
async def test_retry_once_returns_the_first_result_otherwise(first, budget):
    attempt, calls = _attempt_factory([first, {"success": True}])
    assert RETRY_BACKOFF_SECONDS == 0.1
    result = await retry_once(attempt, Deadline(budget))
    assert result == first and len(calls) == 1

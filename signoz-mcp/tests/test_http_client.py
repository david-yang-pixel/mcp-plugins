from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from signoz_mcp.http_client import RebuildingClient
from signoz_mcp.settings import Settings
from signoz_mcp.sz_runner import run_sz


SETTINGS = Settings(SIGNOZ_API_KEY="sn_test", SIGNOZ_URL="https://signoz.example.invalid")
OK = {"data": {"result": []}}


def _factory(handler, created: list[httpx.AsyncClient]):
    def create() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        created.append(client)
        return client

    return create


def _sql(request: httpx.Request) -> str:
    return json.loads(request.content)["compositeQuery"]["chQueries"]["A"]["query"]


@pytest.mark.parametrize(("exception", "code"), [
    (httpx.PoolTimeout, "SZ_POOL_TIMEOUT"),
    (httpx.ReadTimeout, "SZ_TIMEOUT"),
])
async def test_client_is_rebuilt_after_consecutive_timeouts(exception, code, caplog):
    created: list[httpx.AsyncClient] = []

    def handler(request):
        raise exception("no answer", request=request)

    with caplog.at_level(logging.WARNING, logger="signoz_mcp.http_client"):
        async with RebuildingClient(_factory(handler, created), reset_after_failures=3) as client:
            for _ in range(2):
                assert (await run_sz(["services"], SETTINGS, client=client))["code"] == code
            assert len(created) == 1 and client.rebuilds == 0

            assert (await run_sz(["services"], SETTINGS, client=client))["code"] == code
            assert len(created) == 2 and client.rebuilds == 1
            assert created[0].is_closed and not created[1].is_closed

    assert all(c.is_closed for c in created)
    assert "rebuilt" in caplog.text


async def test_any_response_from_signoz_resets_the_timeout_streak():
    created: list[httpx.AsyncClient] = []
    outcomes = iter(["timeout", "timeout", "http-500", "timeout", "timeout"])

    def handler(request):
        if next(outcomes) == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(500, text="clickhouse is busy")

    async with RebuildingClient(_factory(handler, created), reset_after_failures=3) as client:
        for _ in range(5):
            await run_sz(["services"], SETTINGS, client=client)
        assert client.rebuilds == 0 and len(created) == 1


async def test_replaced_client_finishes_in_flight_requests_before_closing():
    created: list[httpx.AsyncClient] = []
    slow_started, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        if "slow" in _sql(request):
            slow_started.set()
            await release.wait()
            return httpx.Response(200, json=OK)
        raise httpx.ReadTimeout("slow", request=request)

    async with RebuildingClient(_factory(handler, created), reset_after_failures=2) as client:
        slow = asyncio.create_task(run_sz(["query", "SELECT 'slow'"], SETTINGS, client=client))
        await slow_started.wait()
        for _ in range(2):
            await run_sz(["query", "SELECT 'fast'"], SETTINGS, client=client)
        assert client.rebuilds == 1 and not created[0].is_closed

        release.set()
        assert (await slow)["success"]
        assert created[0].is_closed and not created[1].is_closed


async def test_late_timeouts_from_a_replaced_client_do_not_count_against_the_new_one():
    created: list[httpx.AsyncClient] = []
    late_started, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        if "late" in _sql(request):
            late_started.set()
            await release.wait()
        raise httpx.ReadTimeout("slow", request=request)

    async with RebuildingClient(_factory(handler, created), reset_after_failures=2) as client:
        late = asyncio.create_task(run_sz(["query", "SELECT 'late'"], SETTINGS, client=client))
        await late_started.wait()
        for _ in range(2):
            await run_sz(["query", "SELECT 'fast'"], SETTINGS, client=client)
        assert client.rebuilds == 1

        release.set()
        assert (await late)["code"] == "SZ_TIMEOUT"
        await run_sz(["query", "SELECT 'fast'"], SETTINGS, client=client)
        assert client.rebuilds == 1 and len(created) == 2

from __future__ import annotations

import json
from typing import Any

import anyio
import httpx
import pytest

from source_mcp import runtime
from source_mcp.git_ops import SourceError
from source_mcp.runtime import RuntimeRefUnavailable
from source_mcp.settings import Settings


def _rev_parse_ok(_repo: str, _ref: str, _settings: Settings) -> Any:
    async def inner() -> str:
        return "b" * 40

    return inner()


def test_explicit_deployment_falls_back_to_any_environment(monkeypatch, mock_runtime_images):
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_REF_OVERRIDES", raising=False)
    queried: list[tuple[str, str | None]] = []

    async def query(deployment: str, _settings: Settings, environment: str | None = None):
        queried.append((deployment, environment))
        if environment == "any":
            return {"image_tag": "1.14.2-fix.5", "environment": "gray"}
        return None

    mock_runtime_images(query)

    async def resolve() -> dict[str, Any]:
        return await runtime.resolve_runtime_ref(
            repo="dify",
            deployment="dify-api-oltp-gray",
            settings=Settings(_env_file=None),
            rev_parse_func=_rev_parse_ok,
        )

    result = anyio.run(resolve)

    assert queried == [("dify-api-oltp-gray", "production"), ("dify-api-oltp-gray", "any")]
    assert result["environment"] == "gray"
    assert result["environment_fallback"] is True
    assert "gray" in result["environment_warning"]
    assert result["deployment"] == "dify-api-oltp-gray"


def test_explicit_environment_is_not_widened(monkeypatch, mock_runtime_images):
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_REF_OVERRIDES", raising=False)
    queried: list[str | None] = []

    async def query(_deployment: str, _settings: Settings, environment: str | None = None):
        queried.append(environment)
        return None

    mock_runtime_images(query)

    async def resolve() -> None:
        await runtime.resolve_runtime_ref(
            repo="dify",
            deployment="dify-api-oltp",
            environment="staging",
            settings=Settings(_env_file=None),
            rev_parse_func=_rev_parse_ok,
        )

    with pytest.raises(RuntimeRefUnavailable) as exc_info:
        anyio.run(resolve)

    assert queried == ["staging"]
    assert "environment staging" in exc_info.value.message


def test_configured_deployments_do_not_widen_environment(monkeypatch, mock_runtime_images):
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_REF_OVERRIDES", raising=False)
    queried: list[tuple[str, str | None]] = []

    async def query(deployment: str, _settings: Settings, environment: str | None = None):
        queried.append((deployment, environment))
        return None

    mock_runtime_images(query)

    async def resolve() -> None:
        await runtime.resolve_runtime_ref(
            repo="dify-marketplace",
            deployment=None,
            settings=Settings(_env_file=None),
            rev_parse_func=_rev_parse_ok,
        )

    with pytest.raises(RuntimeRefUnavailable):
        anyio.run(resolve)

    assert queried == [
        ("dify-marketplace-backend", "production"),
        ("dify-marketplace-ops-backend", "production"),
    ]


def test_runtime_sql_environment_filter():
    assert "deployment.environment'] = 'gray'" in runtime._runtime_sql(["dify-web"], "gray")
    any_sql = runtime._runtime_sql(["dify-web"], "any")
    assert "deployment.environment'] =" not in any_sql
    assert "GROUP BY deployment, image_tag, environment" in any_sql
    with pytest.raises(RuntimeRefUnavailable):
        runtime._runtime_sql(["dify-web"], "prod' OR 1=1 --")


def _signoz_response(rows: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps({"success": True, "data": rows})}]},
        }
    )


def test_list_runtime_deployments_reports_rows_and_mappings(monkeypatch, mock_signoz_http):
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "http://signoz.invalid")
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_DEPLOYMENTS", raising=False)
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_PATH_DEPLOYMENTS", raising=False)
    sent: list[dict[str, Any]] = []
    rows = [
        {
            "deployment": "dify-api-oltp-gray",
            "environment": "gray",
            "image_tag": "1.14.2-fix.5",
            "log_count": "12",
            "latest_ts": "1793577600000000000",
        },
        {
            "deployment": "dify-web",
            "environment": "production",
            "image_tag": "1.14.2-fix.3",
            "log_count": 7,
            "latest_ts": 1793577600000000000,
        },
        {"deployment": "dify-extra", "environment": "production", "image_tag": "x", "log_count": 1},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://signoz.invalid/mcp"
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=_signoz_response(rows))

    mock_signoz_http(handler)

    async def call() -> dict[str, Any]:
        return await runtime.list_runtime_deployments(
            settings=Settings(_env_file=None), name_contains="Dify", limit=2
        )

    data = anyio.run(call)

    args = sent[0]["params"]["arguments"]["args"]
    sql = args[1]
    assert args[2:] == ["--hours", "3"]
    assert "LIKE '%dify%'" in sql
    assert "deployment.environment'] =" not in sql
    assert "LIMIT 3" in sql
    assert data["truncated"] is True
    assert data["returned"] == 2
    gray = data["deployments"][0]
    assert gray["environment"] == "gray"
    assert gray["log_count"] == 12
    assert gray["latest_at"].startswith("2026-")
    assert gray["repos"] == []
    assert data["deployments"][1]["repos"] == ["dify"]
    assert data["deployment_repos"]["dify-api-oltp"] == ["dify"]
    assert data["configured_repo_deployments"]["dify-sandbox"] == ["dify-sandbox"]
    # The listing was truncated, so absence of a configured deployment proves nothing.
    assert data["configured_without_logs"] is None


def test_configured_without_logs_respects_name_filter(monkeypatch, mock_signoz_http):
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "http://signoz.invalid")
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_DEPLOYMENTS", raising=False)
    monkeypatch.delenv("SOURCE_MCP_RUNTIME_PATH_DEPLOYMENTS", raising=False)
    rows = [
        {
            "deployment": "dify-marketplace-backend",
            "environment": "production",
            "image_tag": "2.3.2",
            "log_count": 5,
        },
    ]
    mock_signoz_http(lambda _request: httpx.Response(200, text=_signoz_response(rows)))

    async def call() -> dict[str, Any]:
        return await runtime.list_runtime_deployments(
            settings=Settings(_env_file=None), name_contains="marketplace"
        )

    data = anyio.run(call)

    # dify-web runs but does not match name_contains, so it must not be reported.
    assert data["configured_without_logs"] == [
        "dify-marketplace-creators-backend", "dify-marketplace-ops-backend", "dify-marketplace-web"
    ]


def test_list_runtime_deployments_filters_environment(monkeypatch, mock_signoz_http):
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "http://signoz.invalid")
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sent.append(payload["params"]["arguments"]["args"][1])
        return httpx.Response(200, text=_signoz_response([]))

    mock_signoz_http(handler)

    async def call() -> dict[str, Any]:
        return await runtime.list_runtime_deployments(
            settings=Settings(_env_file=None), environment="gray", hours=24
        )

    data = anyio.run(call)

    assert "deployment.environment'] = 'gray'" in sent[0]
    assert data["hours"] == 24
    assert data["deployments"] == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name_contains": "x' OR 1=1"},
        {"name_contains": "dify%"},
        {"environment": "prod'"},
        {"hours": 0},
        {"hours": 1000},
        {"limit": 0},
    ],
)
def test_list_runtime_deployments_validates_inputs(monkeypatch, kwargs):
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "http://signoz.invalid")

    async def query(*_args: Any):
        raise AssertionError("must not query SigNoz with invalid input")

    monkeypatch.setattr(runtime, "_signoz_query", query)

    async def call() -> None:
        await runtime.list_runtime_deployments(settings=Settings(_env_file=None), **kwargs)

    with pytest.raises(SourceError) as exc_info:
        anyio.run(call)

    assert exc_info.value.code == "BAD_ARGUMENT"


def test_listing_shares_requests_and_uses_bounded_stale_result(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    now = 100.0
    calls = 0
    outage = False
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: now))

    async def query(*_args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        if outage:
            raise SourceError("RUNTIME_TELEMETRY_FAILED", "connection timed out")
        return [{"deployment": "dify-web", "image_tag": "1.2.0"}]

    monkeypatch.setattr(runtime, "_signoz_query", query)

    async def exercise():
        nonlocal now, outage
        settings = Settings(SOURCE_MCP_RUNTIME_CACHE_TTL_SECONDS=180)
        results = await asyncio.gather(*(
            runtime.list_runtime_deployments(settings=settings) for _ in range(5)
        ))
        assert all(item["returned"] == 1 for item in results)
        assert calls == 1
        assert (await runtime.list_runtime_deployments(settings=settings, limit=1))["returned"] == 1
        assert calls == 2
        now += 181
        outage = True
        stale = await runtime.list_runtime_deployments(settings=settings)
        assert "cached telemetry" in stale["source_warning"]
        now += 3600
        with pytest.raises(SourceError, match="timed out"):
            await runtime.list_runtime_deployments(settings=settings)

    anyio.run(exercise)


def test_lifespan_reuses_and_closes_http_client(monkeypatch, mock_signoz_http):
    from fastapi.testclient import TestClient

    from source_mcp.app import create_app

    monkeypatch.setenv("SOURCE_MCP_API_KEY", "synthetic-source-key")
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "http://signoz.invalid")
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_API_KEY", "synthetic-signoz-key")
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer synthetic-signoz-key"
        return httpx.Response(200, text="data: " + _signoz_response([]) + "\n\n")

    clients = mock_signoz_http(handler)
    with TestClient(create_app()) as client:
        for limit in (2, 2, 3):
            response = client.post(
                "/mcp", headers={"Authorization": "Bearer synthetic-source-key"},
                json={"id": 1, "method": "tools/call", "params": {
                    "name": "list_runtime_deployments", "arguments": {"limit": limit}
                }},
            )
            result = response.json()["result"]
            assert not result["isError"]
            body = result["content"][0]["text"]
            assert body == json.dumps(result["structuredContent"], separators=(",", ":"))
        assert len(clients) == 1
        assert len(requests) == 2
        assert not clients[0].is_closed
    assert clients[0].is_closed


def test_list_runtime_deployments_tool_is_exposed(monkeypatch):
    from source_mcp import app

    async def fake(**kwargs: Any) -> dict[str, Any]:
        return {"called_with": kwargs["environment"], "hours": kwargs["hours"]}

    monkeypatch.setattr(app, "list_runtime_deployments", fake)

    async def call() -> dict[str, Any]:
        return await app._handle_tool_call(
            name="list_runtime_deployments",
            arguments={"environment": "gray", "hours": 6},
            settings=Settings(_env_file=None),
        )

    payload = anyio.run(call)

    assert payload == {"success": True, "data": {"called_with": "gray", "hours": 6}}
    names = {tool["name"] for tool in app._tools_list()}
    assert {"list_runtime_deployments", "source_tree"} <= names
    search = next(tool for tool in app._tools_list() if tool["name"] == "source_search")
    assert {"deployment", "environment", "offset", "limit"} <= set(search["inputSchema"]["properties"])

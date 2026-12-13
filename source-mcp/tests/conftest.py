from __future__ import annotations

import re

import pytest


@pytest.fixture(autouse=True)
def _isolate_background_refresh(monkeypatch):
    # Tests must never start the background fetch loop or reach the network.
    monkeypatch.setenv("SOURCE_MCP_BACKGROUND_REFRESH_SECONDS", "0")
    for name in ("SOURCE_MCP_API_KEY", "SOURCE_MCP_GITHUB_TOKEN", "SOURCE_MCP_SIGNOZ_API_KEY"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("SOURCE_MCP_SIGNOZ_MCP_URL", "")
    from source_mcp import git_ops, runtime
    from source_mcp.settings import get_settings

    git_ops._BACKGROUND_STATE.clear()
    git_ops._BACKGROUND_RUN.clear()
    runtime._STANDALONE_CACHE.entries.clear()
    get_settings.cache_clear()
    yield
    git_ops._BACKGROUND_STATE.clear()
    git_ops._BACKGROUND_RUN.clear()
    runtime._STANDALONE_CACHE.entries.clear()
    get_settings.cache_clear()


@pytest.fixture
def mock_runtime_images(monkeypatch):
    from source_mcp import runtime

    def install(query):
        async def query_rows(sql, _hours, settings, _label):
            names = re.search(r"k8s\.deployment\.name'\] IN \(([^)]+)\)", sql)
            environment = re.search(r"deployment\.environment'\] = '([^']+)'", sql)
            rows = []
            for name in re.findall(r"'([^']+)'", names[1]):
                image = await query(name, settings, environment[1] if environment else "any")
                if image is not None:
                    rows.append({"deployment": name, **image})
            return rows

        monkeypatch.setattr(runtime, "_signoz_query", query_rows)

    return install


@pytest.fixture
def mock_signoz_http(monkeypatch):
    import httpx

    new_client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setenv("SOURCE_MCP_SIGNOZ_API_KEY", "synthetic-signoz-key")
        clients = []

        def client_factory(*args, **kwargs):
            client = new_client(*args, transport=httpx.MockTransport(handler), **kwargs)
            clients.append(client)
            return client

        monkeypatch.setattr(httpx, "AsyncClient", client_factory)
        return clients

    return install

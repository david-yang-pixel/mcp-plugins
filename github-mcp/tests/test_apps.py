from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_github_mcp_exposes_only_github_tools(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_MCP_API_KEY", "github-secret")
    from github_mcp.settings import get_settings

    get_settings.cache_clear()
    from github_mcp.app import create_service_app

    client = TestClient(create_service_app("github-mcp"))
    response = client.post(
        "/mcp",
        headers=_auth("github-secret"),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 200
    tool_names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert tool_names == {
        "github_search_prs",
        "github_get_pr",
        "github_search_issues",
        "github_get_issue",
        "github_code_search",
        "github_get_pr_files",
        "github_list_pr_commits",
        "github_list_pr_reviews",
        "github_compare",
        "github_list_issue_comments",
        "github_list_releases",
        "github_get_release",
        "github_get_file",
    }


def test_search_issues_uses_issue_qualifier(monkeypatch) -> None:
    from github_mcp import tools

    requests = []

    def search(request):
        requests.append(request)
        return httpx.Response(200, json={"items": [{"number": 17}]})

    monkeypatch.setattr(tools, "_TRANSPORT", httpx.MockTransport(search))
    settings = SimpleNamespace(github_token="", github_timeout_seconds=10)
    result = asyncio.run(
        tools.handle(
            "github_search_issues",
            {"repo": "langgenius/dify", "query": "workflow timeout", "limit": 4},
            settings,
        )
    )

    assert result["success"] is True
    [request] = requests
    assert request.url.path == "/search/issues"
    assert dict(request.url.params) == {
        "q": "repo:langgenius/dify is:issue workflow timeout",
        "per_page": "4",
        "page": "1",
    }


def test_get_issue_uses_issue_endpoint() -> None:
    from github_mcp.tools import handle

    settings = SimpleNamespace(github_token="", github_timeout_seconds=10)
    with patch("github_mcp.tools._request", new_callable=AsyncMock) as request:
        request.return_value = {"number": 123, "title": "Regression"}
        result = asyncio.run(
            handle(
                "github_get_issue",
                {"repo": "langgenius/dify", "issue_number": 123},
                settings,
            )
        )

    assert result["success"] is True
    assert request.await_args.args[1] == "/repos/langgenius/dify/issues/123"


def test_every_github_tool_is_annotated_read_only(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_MCP_API_KEY", "github-secret")
    from github_mcp.settings import get_settings

    get_settings.cache_clear()
    from github_mcp.app import create_service_app

    client = TestClient(create_service_app("github-mcp"))
    response = client.post(
        "/mcp",
        headers=_auth("github-secret"),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    tools = response.json()["result"]["tools"]
    assert len(tools) == 13
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True, tool["name"]
        assert tool["annotations"]["destructiveHint"] is False, tool["name"]

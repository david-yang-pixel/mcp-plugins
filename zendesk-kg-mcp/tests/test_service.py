import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from zendesk_kg_mcp.app import create_app
from zendesk_kg_mcp.models import RetrievalRequest
from zendesk_kg_mcp.retrieval import ENDPOINT, RetrievalClient, RetrievalError
from zendesk_kg_mcp.settings import Settings

MCP_KEY = "synthetic-mcp-only-key"
UPSTREAM_KEY = "synthetic-upstream-only-key"
HEADERS = {"Authorization": "Bearer " + MCP_KEY, "Accept": "application/json"}
SETTINGS = Settings(api_key=MCP_KEY, upstream_api_key=UPSTREAM_KEY)
RESULT = {"results": [{"ticketId": "test-123", "subject": "Redis timeout", "issueSummary": "Issue",
    "solutionSummary": "Check connectivity", "confidence": 0.4, "confidenceLevel": "low"}],
    "recommendedLinks": [{"url": "https://docs.example.test/redis"}], "searchId": "synthetic-search-id",
    "queryVectorDimension": 3072, "constraintsApplied": {}, "fallbackSuggestion": None,
    "parser": {"keywords": ["redis"]}, "graph": {"nodes": [], "edges": []}, "trace": {"steps": []}}


@pytest.fixture
def probe():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=RESULT)
    backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        yield client, calls


def rpc(client, method, params=None):
    response = client.post("/mcp", headers=HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert response.status_code == 200
    return response.json()


def call(client, arguments):
    return rpc(client, "tools/call", {"name": "search_historical_tickets", "arguments": arguments})


def test_initialize_discovery_and_health_do_not_contact_upstream(probe):
    client, calls = probe
    result = rpc(client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}})
    assert result["result"]["serverInfo"]["name"] == "zendesk-kg-mcp"
    tool = rpc(client, "tools/list")["result"]["tools"][0]
    assert tool["name"] == "search_historical_tickets"
    properties = tool["inputSchema"]["properties"]
    options = {"compact": False, "maxSummaryChars": None, "excludeAttemptedOnly": False, "forceRefresh": False}
    assert set(properties) == RetrievalRequest.model_fields.keys() | options.keys()
    assert {name: properties[name]["default"] for name in options} == options
    for description in (result["result"]["instructions"], tool["description"]):
        assert all(word in description for word in ("SaaS", "Enterprise", "no server-side edition filter", '"attempted"'))
    assert client.get("/health", headers=HEADERS).json() == {"ok": True, "service": "zendesk-kg-mcp"}
    assert client.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert calls == []


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"X-API-Key": "wrong"},
    {"Authorization": "Bearer wrong", "X-API-Key": MCP_KEY}, {"Authorization": "Bearer " + UPSTREAM_KEY}])
def test_unauthorized_requests_never_reach_upstream(probe, headers):
    client, calls = probe
    for path in ("/mcp", "/health"):
        assert client.post(path, headers=headers, json={}).status_code == 401
    assert client.post("/mcp", headers=headers | {"Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).status_code == 401
    assert calls == []


def test_api_key_header_is_supported(probe):
    client, _ = probe
    assert client.get("/health", headers={"X-API-Key": MCP_KEY}).status_code == 200
    response = client.post("/mcp", headers={"X-API-Key": MCP_KEY, "Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert response.status_code == 200 and response.json()["result"]["tools"]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"X-API-Key": "wrong"}])
def test_health_is_public_and_exposes_no_sensitive_data(probe, headers):
    client, calls = probe
    response = client.get("/health", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"ok": True, "service": "zendesk-kg-mcp"}
    assert MCP_KEY not in response.text and UPSTREAM_KEY not in response.text
    assert "www-authenticate" not in response.headers
    assert client.head("/health", headers=headers).status_code == 200
    assert calls == []


def test_mcp_still_requires_credentials_when_health_is_public(probe):
    client, calls = probe
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert client.post("/mcp", headers={"Accept": "application/json"}, json=body).status_code == 401
    assert client.get("/mcp").status_code == 401
    for headers in ({"Authorization": "Bearer wrong"}, {"X-API-Key": "wrong"}):
        assert client.post("/mcp", headers=headers | {"Accept": "application/json"}, json=body).status_code in (401, 403)
    assert calls == []


@pytest.mark.parametrize("path", ["/health/", "/healthz", "/health/x", "/health/../mcp", "/Health",
    "/mcp/health", "/health%2F"])
def test_health_bypass_is_exact_path_only(probe, path):
    client, calls = probe
    assert client.get(path).status_code == 401
    assert calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_health_bypass_is_read_only(probe, method):
    client, _ = probe
    assert client.request(method, "/health").status_code == 401


def test_full_request_mapping_and_response_preservation(probe):
    client, calls = probe
    arguments = {"query": "redis cluster timeout", "topK": 5, "vectorK": 20, "fulltextK": 10,
        "rrfK": 70, "channels": ["issue_vector", "fulltext"], "channelWeights": {"issue_vector": 1.5},
        "filter": {"versions": ["v2.1"], "priority": "high", "status": "closed", "handledBy": "agent@example.test",
            "keywords": ["redis"], "createdAfter": "2025-01-01", "createdBefore": "2025-12-31"},
        "include": ["parser", "fusion", "graph", "embedding2d", "trace"], "orderBy": "createdAt",
        "allowVersionFamilyFallback": True, "recommendedLinkK": 4}
    result = call(client, arguments)["result"]
    assert not result.get("isError")
    assert result["structuredContent"] == RESULT
    assert json.loads(result["content"][0]["text"]) == RESULT
    assert len(calls) == 1 and str(calls[0].url) == ENDPOINT
    assert json.loads(calls[0].content) == arguments
    assert calls[0].headers["authorization"] == "Bearer " + UPSTREAM_KEY
    assert MCP_KEY not in str(calls[0].headers)


def test_defaults_and_optional_fields(probe):
    client, calls = probe
    assert not call(client, {"query": "redis"})["result"].get("isError")
    sent = json.loads(calls[0].content)
    assert sent == {"query": "redis", "topK": 3, "vectorK": 15, "fulltextK": 15, "rrfK": 60,
        "orderBy": "rrfScore", "allowVersionFamilyFallback": False, "recommendedLinkK": 3}


@pytest.mark.parametrize("arguments", [
    {"query": "   "}, {"query": "x", "topK": 21}, {"query": "x", "topK": True},
    {"query": "x", "topK": "3"}, {"query": "x", "vectorK": 51}, {"query": "x", "fulltextK": 0},
    {"query": "x", "rrfK": 0}, {"query": "x", "recommendedLinkK": 11},
    {"query": "x", "channels": ["unknown"]}, {"query": "x", "channels": []},
    {"query": "x", "include": ["unknown"]}, {"query": "x", "orderBy": "unknown"},
    {"query": "x", "channelWeights": {"fulltext": -1}},
    {"query": "x", "allowVersionFamilyFallback": "true"},
    {"query": "x", "filter": {"unknown": "ignored?"}},
    {"query": "x", "filter": {"priority": "critical"}},
    {"query": "x", "filter": {"createdAfter": "2025-13-01"}},
    {"query": "x", "filter": {"createdAfter": "2025-12-31", "createdBefore": "2025-01-01"}},
    {"query": "x", "compact": 1}, {"query": "x", "excludeAttemptedOnly": "true"},
    {"query": "x", "forceRefresh": 1}, {"query": "x", "maxSummaryChars": 0},
    {"query": "x", "maxSummaryChars": 8193},
])
def test_invalid_input_is_rejected_before_upstream(probe, arguments):
    client, calls = probe
    result = call(client, arguments)
    assert "error" in result or result["result"]["isError"]
    assert calls == []


def test_validation_details_redact_values_and_unknown_keys(probe, caplog):
    client, calls = probe
    caplog.set_level("INFO", logger="zendesk_kg_mcp.retrieval")
    marker = "synthetic-user-data-canary"
    result = call(client, {"query": marker, "topK": 21, "channels": [marker],
        "channelWeights": {marker: 1}, "filter": {"createdAfter": marker, marker: marker}})["result"]
    assert result["isError"]
    error = result["structuredContent"]["error"]
    assert error["code"] == "INVALID_ARGUMENTS"
    details = {item["field"]: item["message"] for item in error["details"]}
    assert "less than or equal to 20" in details["topK"]
    assert "issue_vector" in details["channels.0"]
    assert "ISO 8601" in details["filter.createdAfter"]
    assert "keyword_graph" in details["channelWeights.<unknown field>.[key]"]
    assert "filter.<unknown field>" in details
    assert marker not in json.dumps(result) and marker not in caplog.text
    validation_log = json.loads(caplog.records[-1].message)
    assert validation_log == {"elapsed_ms": validation_log["elapsed_ms"], "top_k": None,
        "result_count": 0, "upstream_status": None, "error_code": "INVALID_ARGUMENTS", "cached": False}
    assert calls == []


def test_local_validation_preserves_field_path(probe):
    client, calls = probe
    result = call(client, {"query": "   "})["result"]
    assert result["structuredContent"]["error"]["details"] == [
        {"field": "query", "message": "Value error, query must contain non-whitespace text"},
    ]
    assert calls == []


def test_compact_summary_limits_and_attempted_filter_are_client_side():
    issue = "故障" * 550
    ticket = {"ticketId": "resolved-1", "subject": "Redis timeout", "version": "v2.1", "resolutionStatus": "resolved",
        "confidence": 0.4, "confidenceLevel": "low", "rrfScore": 0.1, "issueSummary": issue,
        "solutionSummary": "Check connection", "recommendedLinks": [{"url": "https://example.test/link"}]}
    payload = {"results": [
        ticket | {"internalDetails": "long"}, {"ticketId": "tried-2", "resolutionStatus": "attempted"},
        {"ticketId": "unknown-3", "resolutionStatus": "unverified", "solutionSummary": None}, {"ticketId": "unknown-4"},
    ], "searchId": "synthetic-search-id", "recommendedLinks": RESULT["recommendedLinks"], "trace": {"steps": []}}
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        result = call(client, {"query": "redis", "compact": True, "excludeAttemptedOnly": True,
            "include": ["trace"]})["result"]["structuredContent"]
        assert result == {"results": [ticket | {"issueSummary": issue[:1000]}, *payload["results"][2:]],
            "searchId": payload["searchId"], "recommendedLinks": payload["recommendedLinks"]}
        shortened = call(client, {"query": "redis", "maxSummaryChars": 3})["result"]["structuredContent"]
        assert shortened["results"][0] == payload["results"][0] | {"issueSummary": issue[:3], "solutionSummary": "Che"}
        assert shortened["results"][1:] == payload["results"][1:]
        assert shortened["trace"] == payload["trace"]
        full = call(client, {"query": "redis"})["result"]["structuredContent"]
        assert full == payload | {"cached": True}
        forced = call(client, {"query": "redis", "forceRefresh": True, "compact": True, "maxSummaryChars": 5})
        refreshed = forced["result"]["structuredContent"]
        assert refreshed["results"][0]["issueSummary"] == issue[:5] and "cached" not in refreshed
    assert len(calls) == 2
    for payload_sent in calls:
        assert not {"compact", "excludeAttemptedOnly", "maxSummaryChars", "forceRefresh", "include"} & payload_sent.keys()


@pytest.mark.parametrize("status,code", [(400, "UPSTREAM_BAD_REQUEST"), (403, "UPSTREAM_AUTH_FAILED"),
    (429, "UPSTREAM_RATE_LIMITED"), (500, "UPSTREAM_HTTP_ERROR"), (302, "UPSTREAM_HTTP_ERROR")])
def test_error_status_redaction_and_redirect_refusal(status, code):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, text=UPSTREAM_KEY + ' private response', headers={"location": "https://untrusted.example/"})
    backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        result = call(client, {"query": "redis"})["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == code
    assert UPSTREAM_KEY not in json.dumps(result)
    assert len(calls) == 1 and str(calls[0].url) == ENDPOINT


@pytest.mark.parametrize("bad_request", [
    {"code": "INVALID_FILTER", "message": UPSTREAM_KEY},
    {"error": {"code": "invalid_filter", "message": UPSTREAM_KEY}},
])
def test_bad_request_preserves_only_allowlisted_code(bad_request):
    backend = RetrievalClient(SETTINGS, httpx.MockTransport(lambda request: httpx.Response(400, json=bad_request)))
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        result = call(client, {"query": "redis"})["result"]
    assert result["structuredContent"]["error"] == {"code": "UPSTREAM_BAD_REQUEST", "upstreamStatus": 400,
        "message": "The knowledge-base API rejected the search parameters.", "upstreamCode": "INVALID_FILTER"}
    assert UPSTREAM_KEY not in json.dumps(result)


def test_bad_request_rejects_unknown_codes_and_oversized_body():
    cases = [{"code": UPSTREAM_KEY}, {"code": "INVALID_FILTER", "message": "x" * 8192}]
    for body in cases:
        backend = RetrievalClient(SETTINGS, httpx.MockTransport(lambda request: httpx.Response(400, json=body)))
        with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
            result = call(client, {"query": "redis"})["result"]
        assert result["structuredContent"]["error"]["code"] == "UPSTREAM_BAD_REQUEST"
        assert "upstreamCode" not in result["structuredContent"]["error"]
        assert UPSTREAM_KEY not in json.dumps(result)


@pytest.mark.parametrize("header,expected", [("42", 42), ("0", 0), ("Tue, 12 May 2026 10:00:00 GMT", None),
    ("2.5", None), ("-3", None), ("9" * 40, None), (UPSTREAM_KEY, None)])
def test_rate_limit_only_returns_bounded_decimal_retry_after(header, expected):
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": header}, text=UPSTREAM_KEY)

    backend = RetrievalClient(SETTINGS, httpx.MockTransport(handler))
    with TestClient(create_app(SETTINGS, backend), base_url="http://localhost") as client:
        result = call(client, {"query": "redis"})["result"]
    error = result["structuredContent"]["error"]
    assert error["upstreamStatus"] == 429
    assert error.get("retryAfterSeconds") == expected
    assert UPSTREAM_KEY not in json.dumps(result)


@pytest.mark.parametrize("exception,code", [(httpx.ReadTimeout("private " + UPSTREAM_KEY), "UPSTREAM_TIMEOUT"),
    (httpx.ConnectError("private " + UPSTREAM_KEY), "UPSTREAM_UNAVAILABLE")])
def test_network_failures_are_sanitized(exception, code):
    def handler(request): raise exception
    with pytest.raises(RetrievalError) as error:
        asyncio.run(RetrievalClient(SETTINGS, httpx.MockTransport(handler)).search(RetrievalRequest(query="redis")))
    assert error.value.code == code and UPSTREAM_KEY not in str(error.value)


@pytest.mark.parametrize("response", [httpx.Response(200, text="html"),
    httpx.Response(200, content=b'{invalid', headers={"content-type": "application/json"}),
    httpx.Response(200, json={"searchId": "x"}), httpx.Response(200, json={"results": "bad", "searchId": "x"}),
    httpx.Response(200, json={"results": ["bad"], "searchId": "x"})])
def test_invalid_upstream_response_fails(response):
    with pytest.raises(RetrievalError) as error:
        asyncio.run(RetrievalClient(SETTINGS, httpx.MockTransport(lambda request: response)).search(RetrievalRequest(query="x")))
    assert error.value.code == "UPSTREAM_INVALID_RESPONSE"


def test_oversized_response_is_bounded():
    settings = Settings(api_key=MCP_KEY, upstream_api_key=UPSTREAM_KEY, max_response_bytes=1024)
    response = httpx.Response(200, json={"results": [], "searchId": "x", "trace": "x" * 2048})
    with pytest.raises(RetrievalError) as error:
        asyncio.run(RetrievalClient(settings, httpx.MockTransport(lambda request: response)).search(RetrievalRequest(query="x")))
    assert error.value.code == "RESPONSE_TOO_LARGE"


def test_missing_credentials_fail_closed():
    with TestClient(create_app(Settings()), base_url="http://localhost") as client:
        response = client.get("/health")
        assert response.status_code == 503
        assert response.json() == {"ok": False, "service": "zendesk-kg-mcp"}
        assert client.post("/mcp", headers=HEADERS, json={}).status_code == 503
        assert client.get("/healthz").status_code == 503
    with TestClient(create_app(Settings(api_key=MCP_KEY)), base_url="http://localhost") as client:
        assert client.get("/health", headers=HEADERS).status_code == 503
        assert client.get("/health").json() == {"ok": False, "service": "zendesk-kg-mcp"}
        assert call(client, {"query": "x"})["result"]["structuredContent"]["error"]["code"] == "NOT_CONFIGURED"


def test_origin_host_and_request_size_protection(probe):
    client, calls = probe
    for headers, expected in [({"Origin": "https://untrusted.example"}, 403), ({"Host": "untrusted.example"}, 421)]:
        response = client.post("/mcp", headers=HEADERS | headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == expected
    assert client.post("/mcp", headers=HEADERS, json={"query": "x" * 70000}).status_code == 413
    assert calls == []


def test_allowed_hosts_env_extends_only_the_host_allowlist(monkeypatch):
    monkeypatch.setenv("ZENDESK_KG_MCP_ALLOWED_HOSTS", '["mcp.internal.test", "mcp-local.test:*"]')
    settings = Settings(api_key=MCP_KEY, upstream_api_key=UPSTREAM_KEY)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        query = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for allowed in ("mcp.internal.test", "mcp-local.test:8000", "zendesk.smlershou.top", "localhost"):
            assert client.post("/mcp", headers=HEADERS | {"Host": allowed}, json=query).status_code == 200
        assert client.post("/mcp", headers=HEADERS | {"Host": "other.test"}, json=query).status_code == 421
        headers = HEADERS | {"Host": "mcp.internal.test", "Origin": "https://mcp.internal.test"}
        assert client.post("/mcp", headers=headers, json=query).status_code == 403


def test_empty_results_are_successful_and_search_id_is_preserved():
    empty = {"results": [], "searchId": "empty-search", "recommendedLinks": []}
    result = asyncio.run(RetrievalClient(SETTINGS, httpx.MockTransport(lambda request: httpx.Response(200, json=empty))).search(RetrievalRequest(query="unknown")))
    assert result == empty

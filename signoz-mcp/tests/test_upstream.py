from __future__ import annotations

import httpx
import pytest

from signoz_mcp.upstream import classify_exception, classify_response


@pytest.mark.parametrize(("status", "body", "kind"), [
    (200, {"data": {"result": []}}, "ok"),
    (200, {"status": "success", "data": {}}, "ok"),
    (200, {"status": "error", "errorType": "bad_data", "error": "x"}, "rejected"),
    (200, "<html>challenge</html>", "rejected"),
    (400, {"status": "error", "errorType": "bad_data", "error": "syntax"}, "rejected"),
    (500, {"status": "error", "errorType": "internal", "error": "memory limit"}, "rejected"),
    (503, {"status": "error", "errorType": "timeout", "error": "deadline"}, "timeout"),
    (500, {"status": "error", "errorType": "canceled", "error": "ctx"}, "timeout"),
    (504, "<html>gateway timeout</html>", "timeout"),
    (524, "", "timeout"),
    (408, "", "timeout"),
    (401, "unauthorized", "rejected"),
    (429, "", "rejected"),
    (502, "<html>bad gateway</html>", "gateway"),
    (500, [1, 2], "gateway"),
    (522, "", "gateway"),
    (302, "", "gateway"),
])
def test_classify_response(status, body, kind):
    if isinstance(body, str):
        response = httpx.Response(status, text=body)
    else:
        response = httpx.Response(status, json=body)
    assert classify_response(response) == kind


@pytest.mark.parametrize(("exc", "kind"), [
    (httpx.PoolTimeout("p"), "pool_timeout"), (httpx.ReadTimeout("r"), "timeout"),
    (httpx.ConnectTimeout("c"), "timeout"), (TimeoutError(), "timeout"),
    (httpx.ConnectError("c"), "unreachable"), (httpx.RemoteProtocolError("p"), "unreachable"),
])
def test_classify_exception(exc, kind):
    assert classify_exception(exc) == kind

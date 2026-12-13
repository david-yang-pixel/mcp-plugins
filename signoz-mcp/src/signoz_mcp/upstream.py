from __future__ import annotations

from typing import Literal

import httpx

Kind = Literal["ok", "rejected", "timeout", "pool_timeout", "unreachable", "gateway"]

_TIMEOUT_STATUSES = {408, 504, 524}
_TIMEOUT_ERROR_TYPES = {"timeout", "canceled"}


def _json_object(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def classify_response(response: httpx.Response) -> Kind:
    """Classify an HTTP response by who answered: SigNoz itself or a gateway in front of it."""
    body = _json_object(response)
    if body is not None and body.get("status") == "error":
        return "timeout" if body.get("errorType") in _TIMEOUT_ERROR_TYPES else "rejected"
    if response.status_code in _TIMEOUT_STATUSES:
        return "timeout"
    if response.is_success:
        return "ok" if body is not None else "rejected"
    if 400 <= response.status_code < 500:
        return "rejected"
    return "gateway"


def classify_exception(exc: BaseException) -> Kind:
    if isinstance(exc, httpx.PoolTimeout):
        return "pool_timeout"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    return "unreachable"

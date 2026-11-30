import asyncio
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
from http.cookiejar import CookieJar, DefaultCookiePolicy
import json
import logging
import random
from time import monotonic
from typing import Any

import httpx

from .models import RetrievalRequest
from .settings import Settings

ENDPOINT = "https://de-zendesk-kg.langgenius.app/v1/retrieval"
MAX_CACHE_ENTRIES = 128
RETRYABLE_STATUSES = {502, 503, 504}
# Only return recognized, fixed codes. Even short upstream strings may contain secrets.
BAD_REQUEST_CODES = frozenset({
    "BAD_REQUEST", "INVALID_ARGUMENT", "INVALID_FILTER", "INVALID_PARAMETERS", "INVALID_PARAMS", "INVALID_QUERY",
    "INVALID_REQUEST", "VALIDATION_ERROR",
})
SUMMARY_FIELDS = ("issueSummary", "solutionSummary")
COMPACT_TICKET_FIELDS = (
    "ticketId", "subject", "version", "resolutionStatus", "confidence", "confidenceLevel", "rrfScore",
    *SUMMARY_FIELDS, "recommendedLinks",
)
COMPACT_RESPONSE_FIELDS = ("results", "searchId", "recommendedLinks")
DEFAULT_COMPACT_SUMMARY_CHARS = 1000

logger = logging.getLogger(__name__)


def log_search(started: float, top_k: int | None, *, result_count: int = 0,
    upstream_status: int | None = None, error_code: str | None = None, cached: bool = False) -> None:
    logger.info(json.dumps({
        "elapsed_ms": round((monotonic() - started) * 1000, 2),
        "top_k": top_k,
        "result_count": result_count,
        "upstream_status": upstream_status,
        "error_code": error_code,
        "cached": cached,
    }))


class RetrievalError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None, *,
        upstream_code: str | None = None, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.upstream_code = upstream_code
        self.retry_after_seconds = retry_after_seconds


class RetrievalClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=settings.timeout_seconds, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            # The shared pool must not carry upstream cookies between searches.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
        )
        self._cache: OrderedDict[bytes, tuple[float, dict[str, Any]]] = OrderedDict()
        self._inflight: dict[bytes, asyncio.Task[tuple[dict[str, Any], int]]] = {}

    async def aclose(self) -> None:
        pending = tuple(self._inflight.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._cache.clear()
        await self._client.aclose()

    async def search(self, request: RetrievalRequest, *, compact: bool = False, max_summary_chars: int | None = None,
        exclude_attempted_only: bool = False, force_refresh: bool = False) -> dict[str, Any]:
        started = monotonic()
        try:
            key = self.settings.upstream_api_key.get_secret_value()
            if not key:
                raise RetrievalError("NOT_CONFIGURED", "The knowledge-base API key is not configured.")
            payload = request.model_dump(mode="json", exclude_none=True)
            if compact:
                payload.pop("include", None)
            cache_key = sha256(json.dumps(payload, sort_keys=True).encode()).digest()
            result, upstream_status = await self._get_result(cache_key, payload, key, force_refresh)
        except RetrievalError as exc:
            log_search(started, request.topK, upstream_status=exc.status, error_code=exc.code)
            raise
        except asyncio.CancelledError:
            log_search(started, request.topK, error_code="CANCELLED")
            raise

        if compact:
            result = {field: result[field] for field in COMPACT_RESPONSE_FIELDS if field in result}
            if max_summary_chars is None:
                max_summary_chars = DEFAULT_COMPACT_SUMMARY_CHARS
        items = result["results"]
        if exclude_attempted_only:
            items = [item for item in items if item.get("resolutionStatus") != "attempted"]
        if compact:
            items = [{field: item[field] for field in COMPACT_TICKET_FIELDS if field in item} for item in items]
        result = deepcopy(result | {"results": items})
        if max_summary_chars is not None:
            for item in result["results"]:
                for field in SUMMARY_FIELDS:
                    if isinstance(item.get(field), str):
                        item[field] = item[field][:max_summary_chars]
        cached = upstream_status is None
        if cached:
            result["cached"] = True
        log_search(started, request.topK, result_count=len(result["results"]), upstream_status=upstream_status, cached=cached)
        return result

    async def _get_result(self, cache_key: bytes, payload: dict[str, Any], key: str,
        force_refresh: bool) -> tuple[dict[str, Any], int | None]:
        # Cache lookup and task registration contain no await and run on the same event loop.
        if not force_refresh and (entry := self._cache.get(cache_key)) is not None:
            expires, result = entry
            if monotonic() < expires:
                self._cache.move_to_end(cache_key)
                return result, None
            del self._cache[cache_key]

        task = self._inflight.get(cache_key)
        if task is None or task.done():
            task = asyncio.create_task(self._fetch_and_cache(cache_key, payload, key))
            self._inflight[cache_key] = task

            def finished(done: asyncio.Task) -> None:
                if self._inflight.get(cache_key) is done:
                    del self._inflight[cache_key]
                # All callers might disconnect while a shared request is still running.
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _fetch_and_cache(self, cache_key: bytes, payload: dict[str, Any], key: str) -> tuple[dict[str, Any], int]:
        result, status = await self._fetch(payload, key)
        if self.settings.cache_ttl_seconds > 0:
            self._cache[cache_key] = (monotonic() + self.settings.cache_ttl_seconds, result)
            self._cache.move_to_end(cache_key)
            if len(self._cache) > MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return result, status

    async def _fetch(self, payload: dict[str, Any], key: str) -> tuple[dict[str, Any], int]:
        try:
            async with asyncio.timeout(self.settings.timeout_seconds) as budget:
                try:
                    return await self._fetch_once(payload, key)
                except (httpx.ConnectError, httpx.ConnectTimeout, RetrievalError) as exc:
                    if isinstance(exc, RetrievalError) and exc.status not in RETRYABLE_STATUSES:
                        raise
                    delay = 0.5 + random.uniform(-0.1, 0.1)
                    if asyncio.get_running_loop().time() + delay >= budget.when():
                        raise
                    await asyncio.sleep(delay)
                return await self._fetch_once(payload, key)
        except (TimeoutError, httpx.TimeoutException):
            raise RetrievalError("UPSTREAM_TIMEOUT", "The knowledge-base search timed out; retry later.") from None
        except httpx.RequestError:
            raise RetrievalError("UPSTREAM_UNAVAILABLE", "Could not connect to the knowledge-base API.") from None

    async def _fetch_once(self, payload: dict[str, Any], key: str) -> tuple[dict[str, Any], int]:
        async with self._client.stream(
            "POST", ENDPOINT, headers={"Authorization": "Bearer " + key, "Accept": "application/json"}, json=payload,
        ) as response:
            status = response.status_code
            if status in (401, 403):
                raise RetrievalError("UPSTREAM_AUTH_FAILED", "The knowledge-base API rejected its API key.", status)
            if status == 400:
                raise RetrievalError("UPSTREAM_BAD_REQUEST", "The knowledge-base API rejected the search parameters.", status,
                    upstream_code=await self._bad_request_code(response))
            if status == 429:
                retry_after = response.headers.get("retry-after", "").strip()
                seconds = int(retry_after) if len(retry_after) <= 10 and retry_after.isascii() and retry_after.isdecimal() else None
                raise RetrievalError("UPSTREAM_RATE_LIMITED", "The knowledge-base API is rate limited; retry later.", status,
                    retry_after_seconds=seconds)
            if not 200 <= status < 300:
                raise RetrievalError("UPSTREAM_HTTP_ERROR", "The knowledge-base API returned an unsuccessful response.", status)
            if not self._is_json(response):
                raise RetrievalError("UPSTREAM_INVALID_RESPONSE", "Expected a JSON knowledge-base response.", status)
            data = await self._read_body(response, self.settings.max_response_bytes)

        try:
            result = json.loads(data)
        except (ValueError, RecursionError):
            raise RetrievalError("UPSTREAM_INVALID_RESPONSE", "The knowledge-base API returned invalid JSON.", status) from None
        if (not isinstance(result, dict) or not isinstance(result.get("results"), list)
                or not all(isinstance(item, dict) for item in result["results"])):
            raise RetrievalError("UPSTREAM_INVALID_RESPONSE", "The knowledge-base response is missing valid results.", status)
        if not isinstance(result.get("searchId"), str) or not result["searchId"]:
            logger.warning("Knowledge-base response is missing a valid searchId")
        return result, status

    async def _bad_request_code(self, response: httpx.Response) -> str | None:
        if not self._is_json(response):
            return None
        try:
            async with asyncio.timeout(1.0):
                data = await self._read_body(response, min(self.settings.max_response_bytes, 8192))
            body = json.loads(data)
        except (TimeoutError, httpx.HTTPError, RetrievalError, ValueError, RecursionError):
            return None
        if not isinstance(body, dict):
            return None
        nested = body.get("error")
        for code in (body.get("code"), nested.get("code") if isinstance(nested, dict) else nested):
            if isinstance(code, str) and (normalized := code.upper()) in BAD_REQUEST_CODES:
                return normalized
        return None

    @staticmethod
    def _is_json(response: httpx.Response) -> bool:
        return response.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"

    @staticmethod
    async def _read_body(response: httpx.Response, limit: int) -> bytearray:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > limit:
                raise RetrievalError("RESPONSE_TOO_LARGE", "Response exceeded the size limit; reduce topK or optional include blocks.",
                    response.status_code)
            data.extend(chunk)
        return data

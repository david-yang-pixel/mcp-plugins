"""HTTP connection pooling, conditional GETs and GitHub error handling."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import sys
import time
from array import array
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .mcp import failure

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_ACCEPT = "application/vnd.github+json"
TEXT_MATCH_ACCEPT = "application/vnd.github.text-match+json"
_CACHE_MAX_ENTRIES = 512
_CACHE_MAX_BYTES = 32 * 1024 * 1024
_CACHE_TTL = 45
_SHA_CACHE_TTL = 3600
_SHA = r"[0-9a-fA-F]{40}"
_SHA_COMPARE = re.compile(rf"/repos/[^/]+/[^/]+/compare/{_SHA}\.\.\.{_SHA}")
_CONTENTS = re.compile(r"/repos/[^/]+/[^/]+/contents(?:/.*)?")
_RETRY_STATUSES = {502, 503, 504}
_MAX_RATE_LIMIT_WAIT = 10

CacheKey = tuple[str, tuple[tuple[str, str], ...], str, str]
RepoKey = tuple[str, str]


@dataclass(slots=True)
class IndexedFile:
    metadata: dict[str, Any]
    text: str
    starts: array

    def size(self) -> int:
        return (
            sys.getsizeof(self) + sys.getsizeof(self.text) + sys.getsizeof(self.starts)
            + sys.getsizeof(self.metadata)
            + sum(sys.getsizeof(k) + sys.getsizeof(v) for k, v in self.metadata.items())
        )


@dataclass(slots=True)
class CachedResponse:
    key: CacheKey
    content: bytes
    headers: dict[str, str]
    expires_at: float
    size: int
    read_once: bool = False
    file: IndexedFile | None = None

    def response(self) -> httpx.Response:
        return httpx.Response(200, content=self.content, headers=self.headers, extensions={"github_entry": self})


class GitHubHTTP:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.responses: OrderedDict[CacheKey, CachedResponse] = OrderedDict()
        self.response_bytes = 0
        self.repo_access: OrderedDict[RepoKey, tuple[float, dict[str, Any]]] = OrderedDict()
        self.pending: dict[CacheKey, asyncio.Task[httpx.Response]] = {}

    async def cancel_pending(self) -> None:
        tasks = tuple(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def get_response(self, key: CacheKey) -> CachedResponse | None:
        entry = self.responses.get(key)
        if entry is not None:
            self.responses.move_to_end(key)
        return entry

    def remove_response(self, key: CacheKey) -> None:
        entry = self.responses.pop(key, None)
        if entry is not None:
            self.response_bytes -= entry.size

    def store_response(self, key: CacheKey, response: httpx.Response, ttl: int) -> None:
        self.remove_response(key)
        directives = {item.strip() for item in response.headers.get("cache-control", "").lower().split(",")}
        if "no-store" in directives:
            return
        if "no-cache" in directives:
            ttl = 0
        headers = {
            name: response.headers[name]
            for name in ("etag", "link", "content-type", "cache-control")
            if name in response.headers
        }
        size = len(response.content) + len(repr(key).encode()) + len(repr(headers).encode()) + 512
        if size > _CACHE_MAX_BYTES:
            return
        while len(self.responses) >= _CACHE_MAX_ENTRIES or self.response_bytes + size > _CACHE_MAX_BYTES:
            self.remove_response(next(iter(self.responses)))
        entry = CachedResponse(key, response.content, headers, time.monotonic() + ttl, size)
        self.responses[key] = entry
        response.extensions["github_entry"] = entry
        self.response_bytes += size

    def attach_file(self, entry: CachedResponse, file: IndexedFile) -> None:
        # Index lifetime follows the exact HTTP response, including eviction or revocation.
        if self.responses.get(entry.key) is not entry or entry.file is not None:
            return
        if any(not isinstance(v, (str, int, type(None))) for v in file.metadata.values()):
            return
        extra = file.size()
        if entry.size + extra > _CACHE_MAX_BYTES:
            return
        self.responses.move_to_end(entry.key)
        while self.response_bytes + extra > _CACHE_MAX_BYTES:
            self.remove_response(next(iter(self.responses)))
        entry.file = file
        entry.size += extra
        self.response_bytes += extra

    def get_repo_access(self, repo: str, token: str) -> dict[str, Any] | None:
        key = (repo.lower(), token_hash(token))
        entry = self.repo_access.get(key)
        if entry is None:
            return None
        expires_at, access = entry
        if expires_at <= time.monotonic():
            del self.repo_access[key]
            return None
        self.repo_access.move_to_end(key)
        return {**access, "cached": True}

    def store_repo_access(self, repo: str, token: str, access: dict[str, Any]) -> None:
        key = (repo.lower(), token_hash(token))
        ttl = 900 if access["accessible"] else 300
        self.repo_access[key] = (time.monotonic() + ttl, access.copy())
        self.repo_access.move_to_end(key)
        if len(self.repo_access) > _CACHE_MAX_ENTRIES:
            self.repo_access.popitem(last=False)


current: ContextVar[GitHubHTTP | None] = ContextVar("github_http", default=None)


@contextmanager
def use(state: GitHubHTTP | None) -> Iterator[None]:
    marker = current.set(state)
    try:
        yield
    finally:
        current.reset(marker)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def request(
    method: str,
    path: str,
    *,
    token: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
    accept: str = DEFAULT_ACCEPT,
    params: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
    etag: str | None = None,
) -> httpx.Response:
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if etag:
        headers["If-None-Match"] = etag
    options = {"params": params, "headers": headers, "json": json, "timeout": timeout}
    url = f"{GITHUB_API_BASE}{path}"
    state = current.get()
    if state is not None and transport is None:
        return await state.client.request(method, url, **options)
    # Direct tool calls and independently injected read/write transports still work.
    async with httpx.AsyncClient(trust_env=False, transport=transport) as client:
        return await client.request(method, url, **options)


def rate_limited(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return response.status_code == 429
    return (
        response.headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in response.headers
        or b"secondary rate limit" in response.content[:500].lower()
    )


def _number(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def rate_limit_details(response: httpx.Response) -> tuple[float | None, str | None]:
    now = time.time()
    reset = _number(response.headers.get("x-ratelimit-reset"))
    if reset is not None and not _iso_timestamp(reset):
        reset = None
    retry_header = response.headers.get("retry-after")
    delay = _number(retry_header)
    if delay is None and retry_header:
        try:
            date = parsedate_to_datetime(retry_header)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            delay = date.timestamp() - now
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if delay is None and reset is not None:
        delay = reset - now
    if delay is None:
        return None, None
    delay = max(0.0, delay)
    return delay, _iso_timestamp(reset if reset is not None else now + delay)


def _iso_timestamp(timestamp: float) -> str | None:
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def error_payload(error: httpx.HTTPError) -> dict[str, Any]:
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        message = f"HTTP {response.status_code}: {response.text[:500]}"
        if rate_limited(response):
            delay, reset_at = rate_limit_details(response)
            return {
                **failure("GITHUB_RATE_LIMITED", message),
                "retry_after_seconds": delay,
                "reset_at": reset_at,
            }
        code = {
            404: "NOT_FOUND",
            401: "GITHUB_AUTH_ERROR",
            403: "GITHUB_FORBIDDEN",
            422: "GITHUB_VALIDATION_ERROR",
        }.get(response.status_code, "GITHUB_API_ERROR")
        return failure(code, message)
    if isinstance(error, httpx.TimeoutException):
        return failure("GITHUB_TIMEOUT", str(error))
    if isinstance(error, httpx.TransportError):
        return failure("GITHUB_NETWORK_ERROR", str(error))
    return failure("GITHUB_API_ERROR", str(error))


async def get(
    path: str,
    *,
    token: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
    accept: str,
    params: dict[str, str] | None,
) -> httpx.Response:
    state = current.get()
    key = (path, tuple(sorted((params or {}).items())), accept, token_hash(token))
    entry = state.get_response(key) if state is not None else None
    if entry is not None and entry.expires_at > time.monotonic():
        return entry.response()

    if state is None or not _CONTENTS.fullmatch(path):
        return await _fetch(key, state, entry, token, timeout, transport, params)

    # Different ranges of one file use the same upstream GET. Do not share
    # across tokens, refs, representations or separate application lifetimes.
    task = state.pending.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_fetch(key, state, entry, token, timeout, transport, params))
        state.pending[key] = task

        def finished(done: asyncio.Task[httpx.Response]) -> None:
            if state.pending.get(key) is done:
                del state.pending[key]
            if not done.cancelled():
                done.exception()  # all waiters might have disconnected

        task.add_done_callback(finished)
    return await asyncio.shield(task)


async def _fetch(
    key: CacheKey,
    state: GitHubHTTP | None,
    entry: CachedResponse | None,
    token: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
    params: dict[str, str] | None,
) -> httpx.Response:
    path, _, accept, _ = key
    etag = entry.headers.get("etag") if entry is not None else None
    transient_retries = 0
    rate_retried = False
    while True:
        try:
            response = await request(
                "GET", path, token=token, timeout=timeout, transport=transport,
                accept=accept, params=params, etag=etag,
            )
        except (httpx.LocalProtocolError, httpx.UnsupportedProtocol):
            raise
        except httpx.TransportError:
            if transient_retries == 2:
                raise
        else:
            if rate_limited(response) and not rate_retried:
                delay, _ = rate_limit_details(response)
                if delay is not None and delay <= _MAX_RATE_LIMIT_WAIT:
                    rate_retried = True
                    await asyncio.sleep(delay)
                    continue
            if response.status_code not in _RETRY_STATUSES or transient_retries == 2:
                break
        await asyncio.sleep(0.25 * (2 ** transient_retries))
        transient_retries += 1

    ref = (params or {}).get("ref", "")
    immutable = _SHA_COMPARE.fullmatch(path) or (_CONTENTS.fullmatch(path) and re.fullmatch(_SHA, ref))
    ttl = _SHA_CACHE_TTL if immutable else _CACHE_TTL
    if response.status_code == 304 and etag and entry is not None and state is not None:
        cached = entry.response()
        for name in ("etag", "link", "cache-control"):
            if name in response.headers:
                cached.headers[name] = response.headers[name]
        if state.responses.get(key) is entry:
            state.store_response(key, cached, ttl)
        return cached
    if state is not None and response.status_code in (401, 403, 404) and not rate_limited(response):
        if state.responses.get(key) is entry:
            state.remove_response(key)
    response.raise_for_status()
    if state is not None and response.status_code == 200:
        state.store_response(key, response, ttl)
    return response

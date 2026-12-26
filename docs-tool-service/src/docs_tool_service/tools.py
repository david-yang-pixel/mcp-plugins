from __future__ import annotations

import asyncio
import html as html_lib
import logging
import math
import re
import xml.etree.ElementTree as ET
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import yaml

from .cache import Cached, Loaded, RefreshCache
from .mcp import failure, optional_int, optional_str, required_str, success
from .settings import Settings

logger = logging.getLogger(__name__)

DOCS_FULL_URLS = {
    "official_docs_community": "https://docs.dify.ai/llms-full.txt",
    "official_docs_enterprise": "https://enterprise-docs.dify.ai/llms-full.txt",
}

# The official full feeds currently contain English pages only. These official
# indexes add the current Chinese and Japanese corpus without relying on a
# third-party search engine or Zendesk Help Center.
DOCS_TRANSLATED_INDEXES = {
    "official_docs_community": (
        "https://docs.dify.ai/_llms/zh.md",
        "https://docs.dify.ai/_llms/ja.md",
    ),
}

COMMUNITY_SOURCE = "official_docs_community"
ENTERPRISE_SOURCE = "official_docs_enterprise"

ENTERPRISE_VERSIONS_INDEX_URL = "https://enterprise-docs.dify.ai/llms.txt"
ENTERPRISE_VERSION_INDEX_TEMPLATE = "https://enterprise-docs.dify.ai/_llms/{language}/{slug}.{extension}"

DOC_LANGUAGES = ("en", "zh", "ja")
# Keep one complete language=all lookup hot.
MAX_VERSION_CORPORA = len(DOC_LANGUAGES)
MAX_CACHED_PAGES = 32
CACHE_SWEEP_SECONDS = 600
DOC_EDITIONS = ("all", "cloud", "self-hosted")

# With edition=cloud, shared pages (API reference, plugin development, learn, ...)
# stay in the results but Cloud-specific pages are preferred. A Cloud page scores
# an IDF-weighted bonus for each matched token. Complete query groups still
# take priority. A value of 0 disables the bonus.
CLOUD_EDITION_BOOST = 5.0

SUMMARY_CHARS = 420
READ_OPTIONS = {
    "refresh": {"type": "boolean", "default": False, "description": "Fetch a new copy of the page"},
    "section": {"type": "string", "default": "", "description": "Start at a matching heading when offset is zero"},
    "query": {"type": "string", "default": "", "description": "Start at the first text match when offset is zero"},
}

SITE_SITEMAP_INDEX_URL = "https://dify.ai/sitemap-index.xml"
DOCS_HOSTS = {"enterprise-docs.dify.ai", "docs.dify.ai"}
SITE_HOSTS = {"dify.ai", "www.dify.ai"}

DEFAULT_READ_CHARS = 18_000
MAX_READ_CHARS = 50_000
MAX_READ_HEADINGS = 100
MAX_READ_HEADING_CHARS = 160
MAX_DOWNLOAD_BYTES = 12_000_000
MAX_REDIRECTS = 5
PAGE_FETCH_CONCURRENCY = 8

TOOLS = [
    {
        "name": "official_docs_search",
        "description": (
            "Full-text search of the latest Dify official documentation corpus in English, "
            "Chinese, and Japanese. Uses Dify official feeds only, never Zendesk Help Center. "
            "Results rank pages matching all query words first, then by matched-word count, "
            "with title/path/heading hits and rare words weighted higher. Each result reports "
            "its language, version family (Enterprise docs only), and edition."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "source": {
                    "type": "string",
                    "default": "auto",
                    "description": (
                        "auto, official_docs_community, or official_docs_enterprise"
                    ),
                },
                "language": {
                    "type": "string",
                    "default": "auto",
                    "description": (
                        "auto, all, en, zh, or ja. auto infers the language from the query "
                        "(kana: ja, Han characters: zh, otherwise en). With no matches, "
                        "versioned searches try English in the same version, and unversioned "
                        "searches try all languages"
                    ),
                },
                "version": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "Enterprise docs version family such as 3.5, 3.5.x, or v3.5.2, or "
                        "latest. Empty means no version filter; a version written as 3.5.x "
                        "or v3.5 in the query is detected automatically. Community docs are "
                        "unversioned and are excluded while a version filter is active"
                    ),
                },
                "edition": {
                    "type": "string",
                    "default": "all",
                    "description": (
                        "all, cloud, or self-hosted. Based on the community docs URL "
                        "section (/cloud/ or /self-host/); shared pages such as API "
                        "reference, plugin development, and learn are kept for both, but "
                        "with cloud, Cloud-specific pages rank above shared pages that "
                        "match the same number of query words. Enterprise docs count as "
                        "self-hosted"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 20,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "official_docs_read",
        "description": (
            "Read a Dify official documentation page. Use offset and max_chars to read "
            "long pages completely without permanent truncation. Returns the page title, "
            "language, version family, edition, and heading offsets; image links and the llms "
            "Documentation Index notice are removed from the content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
                "max_chars": {
                    "type": "integer",
                    "default": DEFAULT_READ_CHARS,
                    "minimum": 1,
                    "maximum": MAX_READ_CHARS,
                },
                **READ_OPTIONS,
            },
            "required": ["url"],
        },
    },
    {
        "name": "official_site_list",
        "description": (
            "List every public dify.ai page from the official sitemap, with cursor pagination."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cursor": {"type": "integer", "default": 0, "minimum": 0},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 100},
                "language": {
                    "type": "string",
                    "default": "auto",
                    "description": "auto, en, zh, ja, or ko",
                },
                "section": {
                    "type": "string",
                    "default": "",
                    "description": "Optional path prefix such as blog, pricing, or legal",
                },
            },
        },
    },
    {
        "name": "official_site_search",
        "description": (
            "Find public dify.ai pages across the complete official sitemap by URL/title. "
            "Use official_site_read to inspect the complete current page content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "language": {
                    "type": "string",
                    "default": "auto",
                    "description": "auto, en, zh, ja, or ko",
                },
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "official_site_read",
        "description": (
            "Read any HTTPS page on the official dify.ai website. Use offset and max_chars "
            "to read long pages completely."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
                "max_chars": {
                    "type": "integer",
                    "default": DEFAULT_READ_CHARS,
                    "minimum": 1,
                    "maximum": MAX_READ_CHARS,
                },
                **READ_OPTIONS,
            },
            "required": ["url"],
        },
    },
]


@dataclass(frozen=True)
class Document:
    title: str
    url: str
    content: str
    source: str
    language: str = ""
    version: str = ""
    edition: str = ""
    # Fixed search-result description, e.g. an API reference page's OpenAPI
    # operation summary and description. Empty means a query-centred snippet.
    summary: str = ""


@dataclass(frozen=True)
class PageReference:
    title: str
    url: str
    description: str


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    description: str
    source: str
    language: str = ""
    version: str | None = None
    edition: str = ""
    matched_terms: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "description": self.description,
            "source": self.source,
            "language": self.language,
            "version": self.version,
            "edition": self.edition,
            "matched_terms": list(self.matched_terms),
        }


class OfficialContentError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ContentState:
    client: httpx.AsyncClient | None = None
    page_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(PAGE_FETCH_CONCURRENCY))
    docs: RefreshCache[str, CorpusSnapshot] = field(default_factory=lambda: RefreshCache(2))
    versions: RefreshCache[str, list[str]] = field(default_factory=lambda: RefreshCache(1))
    version_corpora: RefreshCache[tuple[str, str], CorpusSnapshot] = field(
        default_factory=lambda: RefreshCache(MAX_VERSION_CORPORA)
    )
    sitemap: RefreshCache[str, list[str]] = field(default_factory=lambda: RefreshCache(1))
    pages: RefreshCache[str, ReadPage] = field(default_factory=lambda: RefreshCache(MAX_CACHED_PAGES))


_DEFAULT_STATE = ContentState()
_CONTENT_STATE = ContextVar("official_content", default=_DEFAULT_STATE)


@contextmanager
def use_content_state(state: ContentState | None) -> Iterator[None]:
    token = _CONTENT_STATE.set(state or _DEFAULT_STATE)
    try:
        yield
    finally:
        _CONTENT_STATE.reset(token)


@asynccontextmanager
async def content_lifespan(settings: Settings) -> AsyncIterator[ContentState]:
    async with _http_client(settings) as client:
        state = ContentState(client=client)
        caches = (state.docs, state.versions, state.version_corpora, state.sitemap, state.pages)

        async def sweep() -> None:
            while True:
                await asyncio.sleep(CACHE_SWEEP_SECONDS)
                for cache in caches:
                    cache.prune_expired()
                if settings.docs_prewarm and settings.docs_corpus_ttl_seconds > 0:
                    with use_content_state(state):
                        await _refresh_current(settings)

        tasks = [asyncio.create_task(sweep())]
        if settings.docs_prewarm:
            tasks.append(asyncio.create_task(_prewarm(state, settings)))
        try:
            yield state
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(cache.aclose() for cache in caches))


async def _refresh_current(settings: Settings) -> None:
    """Touch only prewarmed corpora. Fresh hits cost no I/O, stale hits
    start the same shared background refresh as an interactive search.
    """
    for source in DOCS_FULL_URLS:
        try:
            await _load_docs_corpus(source, settings)
        except Exception as exc:
            logger.warning("Scheduled corpus refresh failed for %s: %s", source, type(exc).__name__)


async def _prewarm(state: ContentState, settings: Settings) -> None:
    with use_content_state(state):
        outcomes = await asyncio.gather(
            *(_load_docs_corpus(source, settings) for source in DOCS_FULL_URLS),
            _load_site_urls(settings),
            return_exceptions=True,
        )
    for result in outcomes:
        if isinstance(result, Exception):
            logger.warning("Official content prewarm failed: %s", result)


@asynccontextmanager
async def _client_for(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    client = _CONTENT_STATE.get().client
    if client is not None:
        yield client
    else:
        async with _http_client(settings) as client:
            yield client


@contextmanager
def _refresh_errors() -> Iterator[None]:
    try:
        yield
    except (httpx.HTTPError, ValueError) as exc:
        raise OfficialContentError("OFFICIAL_CONTENT_REFRESH_ERROR", str(exc)) from exc


async def handle(name: str, arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    try:
        if name == "official_docs_search":
            return success(await _docs_search(arguments, settings))

        if name == "official_docs_read":
            url = required_str(arguments, "url")
            _validate_url(url, DOCS_HOSTS)
            return success(await _read_content(url, arguments, settings, prefer_markdown=True))

        if name == "official_site_list":
            cursor = optional_int(arguments, "cursor", 0, minimum=0, maximum=2_147_483_647)
            limit = optional_int(arguments, "limit", 50, minimum=1, maximum=100)
            language = optional_str(arguments, "language", "auto") or "auto"
            section = optional_str(arguments, "section", "")
            urls, refreshed_at = await _load_site_urls(settings)
            filtered = await asyncio.to_thread(_filter_site_urls, urls, language=language, section=section)
            page = filtered[cursor : cursor + limit]
            next_cursor = cursor + len(page)
            if next_cursor >= len(filtered):
                next_cursor = None
            return success(
                {
                    "urls": page,
                    "total": len(filtered),
                    "cursor": cursor,
                    "next_cursor": next_cursor,
                    "refreshed_at_unix": refreshed_at,
                }
            )

        if name == "official_site_search":
            query = required_str(arguments, "query")
            language = optional_str(arguments, "language", "auto") or "auto"
            limit = optional_int(arguments, "limit", 10, minimum=1, maximum=50)
            urls, refreshed_at = await _load_site_urls(settings)
            filtered = await asyncio.to_thread(_filter_site_urls, urls, language=language, section="")
            results = await asyncio.to_thread(_search_site_urls, filtered, query=query, limit=limit)
            return success(
                {
                    "results": results,
                    "indexed_pages": len(filtered),
                    "refreshed_at_unix": refreshed_at,
                }
            )

        if name == "official_site_read":
            url = required_str(arguments, "url")
            _validate_url(url, SITE_HOSTS)
            return success(await _read_content(url, arguments, settings, prefer_markdown=False))

        return failure("UNKNOWN_TOOL", f"unknown tool: {name}")
    except OfficialContentError as exc:
        return failure(exc.code, str(exc))
    except ValueError as exc:
        return failure("BAD_ARGUMENT", str(exc))
    except httpx.HTTPStatusError as exc:
        return failure("OFFICIAL_CONTENT_HTTP_ERROR", f"HTTP {exc.response.status_code}")
    except httpx.HTTPError as exc:
        return failure("OFFICIAL_CONTENT_NETWORK_ERROR", str(exc))
    except Exception as exc:  # noqa: BLE001
        return failure("INTERNAL_ERROR", str(exc))


async def _docs_search(arguments: dict[str, Any], settings: Settings) -> dict[str, Any]:
    query = required_str(arguments, "query")
    source = optional_str(arguments, "source", "auto") or "auto"
    limit = optional_int(arguments, "limit", 5, minimum=1, maximum=20)
    language_arg = _normalize_language_arg(optional_str(arguments, "language", "auto"))
    edition = _normalize_edition(optional_str(arguments, "edition", "all"))
    version = _normalize_version(optional_str(arguments, "version", ""))
    sources = _resolve_sources(source)

    search_query = query
    version_origin = "explicit" if version else None
    if not version and ENTERPRISE_SOURCE in sources:
        detected, remaining = _detect_query_version(
            query, enterprise_only=sources == [ENTERPRISE_SOURCE]
        )
        if detected and remaining.strip():
            version, search_query, version_origin = detected, remaining.strip(), "query"

    if language_arg == "auto":
        languages = [_infer_query_language(search_query)]
    elif language_arg == "all":
        languages = list(DOC_LANGUAGES)
    else:
        languages = [language_arg]

    corpora: list[Cached[CorpusSnapshot]] = []
    notices: list[str] = []
    available_versions: list[str] | None = None
    if not version:
        corpora = list(await asyncio.gather(*(_load_docs_corpus(item, settings) for item in sources)))
    elif ENTERPRISE_SOURCE not in sources:
        notices.append(
            "official_docs_community is unversioned (it only publishes the latest "
            "docs), so a version filter matches nothing there. Use "
            "source=official_docs_enterprise for versioned docs or omit version."
        )
    else:
        available_versions = await _load_enterprise_versions(settings)
        if version == "latest":
            version = available_versions[0] if available_versions else ""
        if COMMUNITY_SOURCE in sources:
            notices.append(
                "official_docs_community is unversioned and was excluded because a "
                "version filter is active."
            )
        if version in available_versions:
            corpora = await _enterprise_version_corpora(version, languages, settings, notices)
        else:
            notices.append(
                f"Enterprise docs version {version or 'latest'} is not published. "
                f"Available versions: {', '.join(available_versions) or 'none'}."
            )

    async def search(
        selected: list[Cached[CorpusSnapshot]], in_languages: list[str]
    ) -> tuple[list[SearchResult], int]:
        if not selected:
            return [], 0
        return await asyncio.to_thread(
            _search_corpora, [entry.value for entry in selected], query=search_query,
            limit=limit, edition=edition, languages=in_languages,
        )

    results, searched_pages = await search(corpora, languages)
    applied_language = language_arg if language_arg != "auto" else languages[0]
    if not results and language_arg == "auto":
        if version and available_versions is not None and version in available_versions and languages != ["en"]:
            english = await _enterprise_version_corpora(version, ["en"], settings, notices)
            corpora.extend(english)
            fallback, english_pages = await search(english, ["en"])
            if fallback:
                notices.append(
                    f"No {languages[0]} results; showing English results for Enterprise docs {version}."
                )
                results, searched_pages, applied_language = fallback, english_pages, "en"
        elif not version:
            fallback, fallback_pages = await search(corpora, list(DOC_LANGUAGES))
            if fallback:
                notices.append(
                    f"No {languages[0]} results for this query; showing results from all languages."
                )
                results, searched_pages, applied_language = fallback, fallback_pages, "all"
    notices.extend(notice for entry in corpora for notice in entry.value.notices)
    if version and not results and available_versions is not None and version in available_versions:
        notices.append(f"No pages in Enterprise docs {version} match this query and its filters.")

    payload: dict[str, Any] = {
        "results": [result.as_dict() for result in results],
        "indexed_pages": sum(len(entry.value.documents) for entry in corpora),
        "searched_pages": searched_pages,
        "sources": sources,
        "languages": list(DOC_LANGUAGES),
        "filters": {
            "language": applied_language,
            "version": version or None,
            "version_origin": version_origin,
            "edition": edition,
        },
        "notices": notices,
        "refreshed_at_unix": min((entry.updated_at for entry in corpora), default=None),
    }
    if version_origin == "query":
        payload["filters"]["query_without_version"] = search_query
    if available_versions is not None:
        payload["available_versions"] = available_versions
    return payload


def _normalize_language_arg(value: str) -> str:
    language = (value or "auto").strip().casefold()
    if language in {"any", "*"}:
        return "all"
    if language not in {"auto", "all", *DOC_LANGUAGES}:
        raise ValueError("language must be auto, all, en, zh, or ja")
    return language


def _normalize_edition(value: str) -> str:
    edition = (value or "all").strip().casefold().replace("_", "-")
    edition = {
        "any": "all",
        "": "all",
        "self-host": "self-hosted",
        "selfhosted": "self-hosted",
        "self hosted": "self-hosted",
    }.get(edition, edition)
    if edition not in DOC_EDITIONS:
        raise ValueError("edition must be all, cloud, or self-hosted")
    return edition


_VERSION_INPUT = re.compile(r"^v?(\d{1,3})[.\-](\d{1,3})(?:[.\-](?:\d{1,4}|x))?$", re.I)
_QUERY_VERSION = re.compile(
    r"(?<![A-Za-z0-9.])(?P<v>v)?(?P<major>\d{1,3})\.(?P<minor>\d{1,3})"
    r"(?:\.(?P<patch>\d{1,4}|x))?(?![A-Za-z0-9.])",
    re.I,
)


def _normalize_version(value: str) -> str:
    version = (value or "").strip().casefold()
    if not version or version in {"all", "any"}:
        return ""
    if version == "latest":
        return "latest"
    match = _VERSION_INPUT.match(version)
    if not match:
        raise ValueError("version must look like 3.5, 3.5.x, v3.5.2, or latest")
    return f"{int(match.group(1))}.{int(match.group(2))}.x"


def _detect_query_version(query: str, *, enterprise_only: bool) -> tuple[str, str]:
    """Find a version family in free text.

    When only Enterprise docs are searched any ``major.minor`` number counts.
    Otherwise only unambiguous forms (``3.5.x`` or ``v3.5``) count, so a query
    such as "python 3.12" does not silently drop the community docs.
    """
    for match in _QUERY_VERSION.finditer(query):
        explicit = bool(match.group("v")) or (match.group("patch") or "").casefold() == "x"
        if not (enterprise_only or explicit):
            continue
        family = f"{int(match.group('major'))}.{int(match.group('minor'))}.x"
        remaining = f"{query[: match.start()]} {query[match.end() :]}"
        remaining = re.sub(r"\s+", " ", remaining).strip()
        return family, remaining
    return "", query


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _infer_query_language(text: str) -> str:
    if re.search(r"[぀-ヿ]", text):
        return "ja"
    if re.search(r"[㐀-䶿一-鿿]", text):
        return "zh"
    return "en"


def _matches_edition(document: Document, edition: str) -> bool:
    if edition == "all" or document.edition == "shared":
        return True
    if edition == "cloud":
        return document.edition == "cloud"
    return document.edition in {"self-hosted", "enterprise"}


_CLOUD_ONLY_MARKERS = re.compile(
    r"only available (?:on|in|for) (?:the )?dify cloud|dify cloud only|cloud[- ]only feature"
    r"|仅(?:适用于|限于?|支持)\s*(?:dify\s*)?cloud|クラウド版のみ",
    re.I,
)
_SELF_HOSTED_ONLY_MARKERS = re.compile(
    r"only available (?:on|in|for) self-host(?:ed|ing)?|self-host(?:ed)?[- ]only"
    r"|community edition only|仅(?:适用于|限于?|支持)\s*(?:自部署|私有化部署|社区版)"
    r"|セルフホスト(?:版)?のみ",
    re.I,
)


def _classify_document(url: str, content: str) -> tuple[str, str, str]:
    """Return (language, version family, edition) for an official docs page."""
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if parts and parts[0] in DOC_LANGUAGES:
        language, rest = parts[0], parts[1:]
    else:
        language, rest = _infer_query_language(content[:4000]), parts
    version = next((part for part in rest[:2] if re.fullmatch(r"\d+\.\d+\.x", part)), "")
    if parsed.hostname == "enterprise-docs.dify.ai":
        return language, version, "enterprise"
    section = rest[0] if rest else ""
    if section == "cloud":
        edition = "cloud"
    elif section in {"self-host", "self-hosted"}:
        edition = "self-hosted"
    else:
        cloud = bool(_CLOUD_ONLY_MARKERS.search(content))
        self_hosted = bool(_SELF_HOSTED_ONLY_MARKERS.search(content))
        if cloud != self_hosted:
            edition = "cloud" if cloud else "self-hosted"
        else:
            edition = "shared"
    return language, version, edition


def _make_document(*, title: str, url: str, content: str, source: str) -> Document:
    cleaned, summary = _index_content(_clean_content(content))
    language, version, edition = _classify_document(url, cleaned)
    return Document(
        title=title,
        url=url,
        content=cleaned,
        source=source,
        language=language,
        version=version,
        edition=edition,
        summary=summary,
    )


# Mintlify adds a machine-translation notice to every zh/ja page; it says
# nothing about the page and only pollutes snippets. official_docs_read keeps it.
_TRANSLATION_NOTICE = re.compile(
    r"(?m)^[ \t]*>[ \t]*(?:本文档由 AI 自动翻译|このドキュメントは AI によって自動翻訳されています)"
    r"[^\n]*(?:\n|$)"
)
# Mintlify API reference pages (zh/ja .md pages, versioned Enterprise pages)
# embed the whole OpenAPI document of one operation as a fenced YAML block:
#   ## OpenAPI
#   ````yaml /zh/api-reference/openapi_service.json post /datasets/{id}/...
_OPENAPI_BLOCK = re.compile(
    r"(?ms)(?:^#{1,6}[ \t]+OpenAPI[ \t]*\n\s*)?"
    r"^(?P<fence>`{3,}|~{3,})[ \t]*ya?ml[ \t]+\S+\.(?:json|ya?ml)[ \t]+"
    r"(?P<method>get|post|put|patch|delete|head|options|trace)[ \t]+(?P<path>/\S*)[ \t]*\n"
    r"(?P<body>.*?)^(?P=fence)[ \t]*$\n?"
)
# The English llms-full.txt feeds only keep the spec reference line:
#   /en/api-reference/openapi_service.json post /apps/annotations
_OPENAPI_REFERENCE_LINE = re.compile(
    r"(?m)^[ \t]*/\S+\.(?:json|ya?ml)[ \t]+"
    r"(?P<method>get|post|put|patch|delete|head|options|trace)[ \t]+(?P<path>/\S*)[ \t]*$"
)
_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")


def _index_content(content: str) -> tuple[str, str]:
    """Return (searchable text, fixed summary) for a cleaned docs page.

    OpenAPI YAML is replaced by a readable rendering of the operation (method,
    path, summary, description, parameter and response descriptions). The
    spec-wide boilerplate repeated on every API page (info, servers, tags,
    components) is dropped so it no longer matches unrelated queries.
    """
    content = _TRANSLATION_NOTICE.sub("", content)
    summaries: list[str] = []

    def render_block(match: re.Match[str]) -> str:
        method, path = match.group("method").upper(), match.group("path")
        spec, operation = _openapi_operation(match.group("body"), match.group("method"), path)
        summary = _operation_text(operation.get("summary"))
        description = _operation_text(operation.get("description"))
        lead = " — ".join(part for part in (summary, description) if part)
        if lead:
            summaries.append(lead)
        lines = [f"{method} {path}", "", summary, "", description, ""]
        lines.extend(
            f"- {name}: {text}" if text else f"- {name}"
            for name, text in _operation_fields(operation, spec)
        )
        return "\n".join(lines).strip() + "\n"

    content = _OPENAPI_BLOCK.sub(render_block, content)
    content = _OPENAPI_REFERENCE_LINE.sub(
        lambda match: f"{match.group('method').upper()} {match.group('path')}", content
    )
    content = re.sub(r"\n{3,}", "\n\n", content).strip()
    summary = _truncate(summaries[0], SUMMARY_CHARS) if summaries else ""
    return content, summary


def _openapi_operation(
    body: str, method: str, path: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (whole spec, the page's operation object); empty dicts if unparsable."""
    try:
        spec = yaml.load(body, Loader=_YAML_LOADER)
    except yaml.YAMLError:
        return {}, {}
    if not isinstance(spec, dict):
        return {}, {}
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return spec, {}
    item = paths.get(path)
    if not isinstance(item, dict):
        item = next((value for value in paths.values() if isinstance(value, dict)), {})
    operation = item.get(method.casefold())
    if not isinstance(operation, dict):
        operation = next(
            (item[key] for key in _HTTP_METHODS if isinstance(item.get(key), dict)), {}
        )
    return spec, operation


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _operation_text(value: Any) -> str:
    return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""


def _operation_fields(operation: dict[str, Any], spec: dict[str, Any]) -> list[tuple[str, str]]:
    """Parameter, request body field and response descriptions of one operation.

    Local ``$ref`` pointers (``#/components/...``) are followed, so fields of
    referenced schemas stay searchable even though ``components`` is dropped.
    """
    fields: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def resolve(node: Any, trail: tuple[str, ...] = ()) -> tuple[Any, tuple[str, ...]]:
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            ref = node["$ref"]
            if not ref.startswith("#/") or ref in trail or len(trail) > 20:
                return {}, trail
            trail = (*trail, ref)
            target: Any = spec
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                target = target.get(part) if isinstance(target, dict) else None
            node = target
        return node, trail

    def add(name: Any, description: Any) -> None:
        item = (str(name), _operation_text(description))
        if item[0] and item not in seen:
            seen.add(item)
            fields.append(item)

    def walk_schema(schema: Any, depth: int = 0, trail: tuple[str, ...] = ()) -> None:
        schema, trail = resolve(schema, trail)
        if not isinstance(schema, dict) or depth > 6:
            return
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for name, child in properties.items():
                child_schema, _ = resolve(child, trail)
                description = (child.get("description") if isinstance(child, dict) else "") or (
                    child_schema.get("description") if isinstance(child_schema, dict) else ""
                )
                add(name, description)
                walk_schema(child, depth + 1, trail)
        walk_schema(schema.get("items"), depth + 1, trail)
        for key in ("allOf", "oneOf", "anyOf"):
            children = schema.get(key)
            for child in children if isinstance(children, list) else []:
                walk_schema(child, depth + 1, trail)

    parameters = operation.get("parameters")
    for parameter in parameters if isinstance(parameters, list) else []:
        parameter, _ = resolve(parameter)
        if isinstance(parameter, dict):
            add(parameter.get("name", ""), parameter.get("description"))
    body, _ = resolve(operation.get("requestBody"))
    if isinstance(body, dict) and isinstance(body.get("content"), dict):
        for media in body["content"].values():
            if isinstance(media, dict):
                schema, _ = resolve(media.get("schema"))
                if isinstance(schema, dict) and schema.get("description"):
                    add("body", schema.get("description"))
                walk_schema(media.get("schema"))
    responses = operation.get("responses")
    for status, response in (responses.items() if isinstance(responses, dict) else []):
        response, _ = resolve(response)
        if isinstance(response, dict):
            add(status, response.get("description"))
    return fields


def _truncate(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def _load_enterprise_versions(settings: Settings, *, refresh: bool = False) -> list[str]:
    async def load() -> Loaded[list[str]]:
        with _refresh_errors():
            async with _client_for(settings) as client:
                text, _, _ = await _fetch_text_with_client(
                    client, ENTERPRISE_VERSIONS_INDEX_URL,
                    allowed_hosts=DOCS_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
                )
            versions = await asyncio.to_thread(_parse_enterprise_versions, text)
            if not versions:
                raise ValueError("official Enterprise version index is empty")
            return Loaded(versions)

    cached = await _CONTENT_STATE.get().versions.get(
        "versions", load, ttl=settings.docs_corpus_ttl_seconds, stale=settings.docs_stale_ttl_seconds,
        refresh=refresh,
    )
    return cached.value


def _parse_enterprise_versions(text: str) -> list[str]:
    versions = {
        f"{int(major)}.{int(minor)}.x"
        for major, minor in re.findall(r"/_llms/[a-z]{2}/(\d+)-(\d+)-x\.(?:txt|md)\b", text)
    }
    return sorted(versions, key=_version_key, reverse=True)


def _enterprise_index_url(version: str, language: str, *, extension: str) -> str:
    return ENTERPRISE_VERSION_INDEX_TEMPLATE.format(
        language=language, slug=version.replace(".", "-"), extension=extension,
    )


async def _enterprise_version_corpora(
    version: str,
    languages: list[str],
    settings: Settings,
    notices: list[str],
) -> list[Cached[CorpusSnapshot]]:
    corpora = await asyncio.gather(*(
        _load_enterprise_version_corpus(version, language, settings) for language in languages
    ))
    selected: list[Cached[CorpusSnapshot]] = []
    for language, entry in zip(languages, corpora, strict=True):
        if not entry.value.documents:
            notices.append(f"Enterprise docs {version} is not published in language {language}.")
            continue
        selected.append(entry)
    return selected


async def _load_enterprise_version_corpus(
    version: str,
    language: str,
    settings: Settings,
) -> Cached[CorpusSnapshot]:
    async def load() -> Loaded[CorpusSnapshot]:
        with _refresh_errors():
            async with _client_for(settings) as client:
                index_url = _enterprise_index_url(version, language, extension="txt")
                references = await _load_page_references(client, index_url, optional_root=True)
                if references is None and language != "en":
                    index_url = _enterprise_index_url(version, language, extension="md")
                    references = await _load_page_references(client, index_url, optional_root=True)
                documents, notice = await _fetch_documents(client, references or [], source=ENTERPRISE_SOURCE)
            selected = [
                document for document in documents
                if document.version == version and document.language == language
            ]
            snapshot = await asyncio.to_thread(_build_corpus, selected, notices=(notice,) if notice else ())
            return Loaded(snapshot, partial=bool(notice))

    return await _CONTENT_STATE.get().version_corpora.get(
        (version, language), load,
        ttl=settings.docs_corpus_ttl_seconds, stale=settings.docs_stale_ttl_seconds,
    )


async def _load_docs_corpus(source: str, settings: Settings) -> Cached[CorpusSnapshot]:
    async def load() -> Loaded[CorpusSnapshot]:
        with _refresh_errors():
            snapshot = await _refresh_docs_corpus(source, settings)
        return Loaded(snapshot, partial=bool(snapshot.notices))

    return await _CONTENT_STATE.get().docs.get(
        source, load, ttl=settings.docs_corpus_ttl_seconds, stale=settings.docs_stale_ttl_seconds
    )


async def _refresh_docs_corpus(source: str, settings: Settings) -> CorpusSnapshot:
    if source == ENTERPRISE_SOURCE:
        # A stale version list would pin old translations for another corpus TTL.
        latest, *_ = await _load_enterprise_versions(settings, refresh=True)
        indexes = [_enterprise_index_url(latest, lang, extension="md") for lang in ("zh", "ja")]
    else:
        indexes = DOCS_TRANSLATED_INDEXES[source]

    async with _client_for(settings) as client:
        full_text, _, _ = await _fetch_text_with_client(
            client, DOCS_FULL_URLS[source], allowed_hosts=DOCS_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
        )
        documents = await asyncio.to_thread(_parse_llms_full, full_text, source=source)
        del full_text
        translated = [
            await _load_page_references(client, index, optional_root=source == ENTERPRISE_SOURCE)
            for index in indexes
        ]
        existing_urls = {document.url for document in documents}
        references = _dedupe_references([
            reference
            for group in translated if group is not None
            for reference in group
            if _without_markdown_suffix(reference.url) not in existing_urls
        ])
        extra, notice = await _fetch_documents(client, references, source=source)
        documents.extend(extra)

    if not documents:
        raise ValueError(f"official docs corpus is empty: {source}")
    notices = (notice,) if notice else ()
    previous = _CONTENT_STATE.get().docs.peek(source)
    return await asyncio.to_thread(_build_corpus, documents, notices=notices, previous=previous)


async def _load_page_references(
    client: httpx.AsyncClient,
    root_index_url: str,
    *,
    optional_root: bool = False,
) -> list[PageReference] | None:
    pending = [root_index_url]
    seen_indexes: set[str] = set()
    references: list[PageReference] = []
    while pending:
        index_url = pending.pop()
        if index_url in seen_indexes:
            continue
        seen_indexes.add(index_url)
        try:
            text, _, _ = await _fetch_text_with_client(
                client, index_url, allowed_hosts=DOCS_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
            )
        except httpx.HTTPStatusError as exc:
            if optional_root and index_url == root_index_url and exc.response.status_code == 404:
                return None
            raise
        for reference in await asyncio.to_thread(_parse_llms_index, text):
            if "/_llms/" in reference.url:
                if reference.url not in seen_indexes:
                    pending.append(reference.url)
            elif reference.url.endswith(".md"):
                references.append(reference)
    return _dedupe_references(references)


async def _fetch_documents(
    client: httpx.AsyncClient,
    references: list[PageReference],
    *,
    source: str,
) -> tuple[list[Document], str]:
    # Share the page budget across community, enterprise and version loads.
    # A fixed number of workers bounds pending tasks even for huge indexes.
    state = _CONTENT_STATE.get()
    slots = state.page_slots if state is not _DEFAULT_STATE else asyncio.Semaphore(PAGE_FETCH_CONCURRENCY)
    pending = iter(enumerate(references))
    outcomes: list[Document | Exception | None] = [None] * len(references)

    async def fetch(reference: PageReference) -> Document:
        async with slots:
            content, _, url = await _fetch_text_with_client(
                client, reference.url, allowed_hosts=DOCS_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
            )
            return await asyncio.to_thread(_document_from_page, reference, url, content, source)

    async def worker() -> None:
        for index, reference in pending:
            try:
                outcomes[index] = await fetch(reference)
            except (httpx.HTTPError, OfficialContentError, ValueError) as exc:
                outcomes[index] = exc.with_traceback(None)

    async with asyncio.TaskGroup() as group:
        for _ in range(min(PAGE_FETCH_CONCURRENCY, len(references))):
            group.create_task(worker())
    documents: list[Document] = []
    errors: list[Exception] = []
    for outcome in outcomes:
        if isinstance(outcome, Document):
            documents.append(outcome)
        else:
            assert isinstance(outcome, Exception)
            errors.append(outcome)
    if not errors:
        return documents, ""
    notice = f"Partial official docs corpus for {source}: {len(errors)} of {len(references)} pages failed."
    if not documents or len(errors) * 5 > len(references):
        first = errors[0]
        code = first.code if isinstance(first, OfficialContentError) else "OFFICIAL_CONTENT_REFRESH_ERROR"
        raise OfficialContentError(code, f"{notice} First failure: {first}") from first
    logger.warning("%s First failure: %s", notice, errors[0])
    return documents, notice


def _document_from_page(
    reference: PageReference, final_url: str, content: str, source: str,
) -> Document:
    return _make_document(
        title=reference.title or _extract_title(content),
        url=_without_markdown_suffix(final_url),
        content=content,
        source=source,
    )


async def _load_site_urls(settings: Settings) -> tuple[list[str], float]:
    async def load() -> Loaded[list[str]]:
        with _refresh_errors():
            async with _client_for(settings) as client:
                index_text, _, _ = await _fetch_text_with_client(
                    client, SITE_SITEMAP_INDEX_URL, allowed_hosts=SITE_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
                )
                sitemap_urls = await asyncio.to_thread(_parse_sitemap, index_text)
                page_urls: list[str] = []
                for sitemap_url in sitemap_urls:
                    sitemap_text, _, _ = await _fetch_text_with_client(
                        client, sitemap_url, allowed_hosts=SITE_HOSTS, max_bytes=MAX_DOWNLOAD_BYTES,
                    )
                    page_urls.extend(await asyncio.to_thread(_parse_sitemap, sitemap_text))
            return Loaded(_dedupe_urls(url for url in page_urls if _is_allowed(url, SITE_HOSTS)))

    entry = await _CONTENT_STATE.get().sitemap.get(
        "site", load, ttl=settings.docs_cache_ttl_seconds, stale=settings.docs_stale_ttl_seconds,
    )
    return entry.value, entry.updated_at


def _parse_llms_full(content: str, *, source: str) -> list[Document]:
    content = content.replace("\r\n", "\n")
    marker = re.compile(
        r"(?m)^# (?P<title>[^\n]+)\nSource: (?P<url>https://[^\s]+)\s*$"
    )
    matches = list(marker.finditer(content))
    documents: list[Document] = []
    for index, match in enumerate(matches):
        url = match.group("url").strip()
        if not _is_allowed(url, DOCS_HOSTS):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        documents.append(
            _make_document(
                title=match.group("title").strip(),
                url=url,
                content=content[match.end() : end],
                source=source,
            )
        )
    return _dedupe_documents(documents)


def _parse_llms_index(content: str) -> list[PageReference]:
    pattern = re.compile(
        r"^- \[(?P<title>.+?)\]\((?P<url>https://[^)]+)\)(?:: (?P<desc>.*))?$"
    )
    references: list[PageReference] = []
    for raw_line in content.splitlines():
        match = pattern.match(raw_line.strip())
        if not match:
            continue
        url = match.group("url").strip()
        if not _is_allowed(url, DOCS_HOSTS):
            continue
        references.append(
            PageReference(
                title=match.group("title").strip(),
                url=url,
                description=(match.group("desc") or "").strip(),
            )
        )
    return references


def _parse_sitemap(content: str) -> list[str]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError("invalid official sitemap XML") from exc
    urls: list[str] = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == "loc" and element.text:
            urls.append(element.text.strip())
    return urls


_STOPWORDS = frozenset(
    """a an and are as at be by can could do does for from get how i if in into is it its
    me my not of on or should that the this to use using via was what when where which
    who why will with you your 的 是 吗 呢 啊 在 于 和 与 了""".split()
)
_CJK_QUESTIONS = re.compile(r"为什么|怎么(?:样)?|怎样|什么|如何|请问|请帮我|能否|是否|可不可以")
_TOKEN_RUNS = re.compile(r"[a-z0-9]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U000323af]+")
_FIELD_WEIGHTS = (12.0, 8.0, 6.0, 3.0)  # title, headings, URL path, body
_FIELD_LENGTH_NORMALIZATION = (0.25, 0.35, 0.25, 0.65)
_HEADING_LINE = re.compile(r"(?m)^ {0,3}(?P<marker>#{1,6})[ \t]+(?P<title>[^\n]+)")


def _tokens(normalized: str, *, for_index: bool = False, strip_questions: bool = False) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RUNS.finditer(normalized):
        run = match.group()
        if run.isascii():
            tokens.append(run)
            continue
        for span in _CJK_QUESTIONS.split(run) if strip_questions else (run,):
            if strip_questions:
                span = span.rstrip("的吗呢啊")
            if len(span) == 1 or for_index:
                tokens.extend(span)
            tokens.extend(span[i : i + 2] for i in range(len(span) - 1))
    return tokens


def _query_terms(normalized: str) -> list[str]:
    tokens = _tokens(normalized, strip_questions=True)
    meaningful = [token for token in tokens if token not in _STOPWORDS]
    return list(dict.fromkeys(meaningful or tokens or _tokens(normalized)))


def _term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term)
    if term.isascii():
        return re.compile(rf"(?<![0-9a-z]){escaped}")
    return re.compile(escaped)


class _Posting(Mapping[int, tuple[int, ...]]):
    """Append in document order, then scan sequentially for BM25F."""

    __slots__ = ("ids", "frequencies")

    def __init__(self) -> None:
        self.ids: list[int] = []
        self.frequencies: list[tuple[int, ...]] = []

    def __len__(self) -> int:
        return len(self.ids)

    def __iter__(self) -> Iterator[int]:
        return iter(self.ids)

    def __getitem__(self, key: int) -> tuple[int, ...]:
        index = bisect_left(self.ids, key)
        if index == len(self.ids) or self.ids[index] != key:
            raise KeyError(key)
        return self.frequencies[index]

    def pairs(self) -> Iterator[tuple[int, tuple[int, ...]]]:
        return zip(self.ids, self.frequencies, strict=True)


@dataclass(frozen=True)
class CorpusSnapshot:
    documents: tuple[Document, ...]
    fields: tuple[tuple[str, ...], ...]
    field_lengths: tuple[tuple[int, ...], ...]
    postings: dict[str, _Posting]
    ascii_vocabulary: tuple[str, ...]
    notices: tuple[str, ...]


def _build_corpus(
    documents: list[Document], *, notices: tuple[str, ...] = (), previous: CorpusSnapshot | None = None,
) -> CorpusSnapshot:
    unique = tuple(_dedupe_documents(documents))
    if previous is not None and previous.notices == notices and previous.documents == unique:
        return previous
    fields: list[tuple[str, ...]] = []
    lengths: list[tuple[int, ...]] = []
    postings: dict[str, _Posting] = defaultdict(_Posting)
    # Most terms have identical field frequencies (e.g. once in the body).
    # Share immutable tuples within this build, never across cache lifetimes.
    frequencies: dict[tuple[int, ...], tuple[int, ...]] = {}
    for doc_id, document in enumerate(unique):
        headings = " ".join(
            match.group("title") for _, prose in _prose_chunks(document.content)
            for match in _HEADING_LINE.finditer(prose)
        )
        parts = tuple(map(_normalize, (document.title, headings, urlparse(document.url).path, document.content)))
        fields.append(parts)
        counts = tuple(Counter(_tokens(part, for_index=True)) for part in parts)
        lengths.append(tuple(count.total() for count in counts))
        for term in set().union(*counts):
            tf = (counts[0][term], counts[1][term], counts[2][term], counts[3][term])
            posting = postings[term]
            posting.ids.append(doc_id)
            posting.frequencies.append(frequencies.setdefault(tf, tf))
    return CorpusSnapshot(
        unique, tuple(fields), tuple(lengths), dict(postings),
        tuple(sorted(term for term in postings if term.isascii())), notices,
    )


def _term_postings(
    corpus: CorpusSnapshot, term: str, eligible: set[int]
) -> dict[int, tuple[int, ...]]:
    if not term.isascii():
        exact = corpus.postings.get(term)
        return {i: tf for i, tf in exact.pairs() if i in eligible} if exact else {}

    # Word-prefix matches keep "timeout" discoverable in "timeouts" while
    # excluding words such as "rapid" from searches for "api".
    vocabulary = corpus.ascii_vocabulary
    posting: dict[int, tuple[int, ...]] = {}
    index = bisect_left(vocabulary, term)
    while index < len(vocabulary) and vocabulary[index].startswith(term):
        for doc_id, counts in corpus.postings[vocabulary[index]].pairs():
            if doc_id not in eligible:
                continue
            previous = posting.get(doc_id)
            posting[doc_id] = counts if previous is None else (
                previous[0] + counts[0], previous[1] + counts[1],
                previous[2] + counts[2], previous[3] + counts[3],
            )
        index += 1
    return posting


def _bm25f(
    frequencies: tuple[int, ...], lengths: tuple[int, ...], averages: tuple[float, ...]
) -> float:
    # Body-only matches dominate large postings. Avoid creating a generator
    # for the three empty fields while preserving the same BM25F arithmetic.
    if not (frequencies[0] or frequencies[1] or frequencies[2]):
        b = _FIELD_LENGTH_NORMALIZATION[3]
        weighted_frequency = _FIELD_WEIGHTS[3] * frequencies[3] / (1 - b + b * lengths[3] / averages[3])
    else:
        weighted_frequency = sum(
            weight * frequency / (1 - b + b * length / average)
            for frequency, length, average, weight, b in zip(
                frequencies, lengths, averages, _FIELD_WEIGHTS, _FIELD_LENGTH_NORMALIZATION
            )
            if frequency
        )
    k1 = 12.0
    return (k1 + 1) * weighted_frequency / (k1 + weighted_frequency)


def _search_documents(
    documents: list[Document], *, query: str, limit: int, edition: str = "all",
) -> list[SearchResult]:
    results, _ = _search_corpora([_build_corpus(documents)], query=query, limit=limit, edition=edition)
    return results


def _search_corpora(
    corpora: list[CorpusSnapshot], *, query: str, limit: int, edition: str,
    languages: list[str] | None = None,
) -> tuple[list[SearchResult], int]:
    normalized = _normalize(query)
    terms = _query_terms(normalized)
    eligible = [
        {doc_id for doc_id, document in enumerate(corpus.documents)
         if (languages is None or document.language in languages) and _matches_edition(document, edition)}
        for corpus in corpora
    ]
    total = sum(map(len, eligible))
    if not terms or not total:
        return [], total

    phrase = normalized if len(terms) > 1 else ""
    cjk_phrases = {
        part: set(_tokens(part))
        for run in _TOKEN_RUNS.findall(normalized) if not run.isascii()
        for span in _CJK_QUESTIONS.split(run)
        if len(part := span.rstrip("的吗呢啊")) > 2
    }
    standalone_terms = set(terms).difference(*cjk_phrases.values())
    field_lengths = (corpus.field_lengths[doc_id] for corpus, ids in zip(corpora, eligible) for doc_id in ids)
    totals = [0] * len(_FIELD_WEIGHTS)
    for lengths in field_lengths:
        for field_id, length in enumerate(lengths):
            totals[field_id] += length
    averages = tuple(max(length / total, 1) for length in totals)

    idf: dict[str, float] = {}
    candidates: dict[tuple[int, int], list[tuple[str, float]]] = defaultdict(list)
    for term in terms:
        postings = [_term_postings(corpus, term, ids) for corpus, ids in zip(corpora, eligible)]
        frequency = sum(map(len, postings))
        idf[term] = math.log1p((total - frequency + 0.5) / (frequency + 0.5))
        for corpus_id, (corpus, posting) in enumerate(zip(corpora, postings)):
            for doc_id, counts in posting.items():
                score = _bm25f(counts, corpus.field_lengths[doc_id], averages)
                candidates[corpus_id, doc_id].append((term, score))

    scored: list[tuple[int, float, Document, tuple[str, ...]]] = []
    for (corpus_id, doc_id), matches in candidates.items():
        corpus = corpora[corpus_id]
        document = corpus.documents[doc_id]
        boost = CLOUD_EDITION_BOOST if edition == document.edition == "cloud" else 0.0
        score = sum(idf[term] * (weight + boost) for term, weight in matches)
        title, headings, path, body = corpus.fields[doc_id]
        if phrase:
            score += 30.0 * (phrase in title) + 20.0 * (phrase in headings) + 10.0 * (phrase in body)
        matched = tuple(term for term, _ in matches)
        coverage = len(standalone_terms.intersection(matched))
        for part, bigrams in cjk_phrases.items():
            if bigrams.issubset(matched):
                title_hit, heading_hit, path_hit, body_hit = (part in value for value in (title, headings, path, body))
                if title_hit or heading_hit or path_hit or body_hit:
                    coverage += 1
                    if part != phrase:
                        score += 16.0 * title_hit + 14.0 * heading_hit + 2.0 * body_hit
        scored.append((coverage, score, document, matched))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2].title.casefold(), item[2].url))

    patterns = {term: _term_pattern(term) for term in terms}
    results = [
        SearchResult(
            title=document.title,
            url=document.url,
            description=document.summary or _make_snippet(
                document.content, phrase, sorted(matched, key=lambda term: -idf[term]), patterns=patterns,
            ),
            source=document.source,
            language=document.language,
            version=document.version or None,
            edition=document.edition,
            matched_terms=matched,
        )
        for _, _, document, matched in scored[:limit]
    ]
    return results, total


def _search_site_urls(urls: list[str], *, query: str, limit: int) -> list[dict[str, str]]:
    normalized = _normalize(query)
    tokens = _tokens(normalized)
    scored: list[tuple[int, str, str]] = []
    for url in urls:
        title = _title_from_url(url)
        normalized_title = _normalize(title)
        haystack = _normalize(f"{title} {url}")
        score = 0
        if normalized in normalized_title:
            score += 20
        if normalized in haystack:
            score += 10
        score += sum(3 for token in tokens if token in haystack)
        if score:
            scored.append((score, title, url))
    scored.sort(key=lambda item: (-item[0], item[1].casefold(), item[2]))
    return [{"title": title, "url": url} for _, title, url in scored[:limit]]


@dataclass(frozen=True)
class Heading:
    title: str
    offset: int
    level: int


@dataclass(frozen=True)
class ReadPage:
    title: str
    content: str
    url: str
    headings: tuple[Heading, ...]
    language: str = ""
    version: str = ""
    edition: str = ""


async def _read_content(
    url: str,
    arguments: dict[str, Any],
    settings: Settings,
    *,
    prefer_markdown: bool,
) -> dict[str, Any]:
    offset = optional_int(arguments, "offset", 0, minimum=0, maximum=2_147_483_647)
    max_chars = optional_int(arguments, "max_chars", DEFAULT_READ_CHARS, minimum=1, maximum=MAX_READ_CHARS)
    section = optional_str(arguments, "section")
    query = optional_str(arguments, "query")
    refresh = arguments.get("refresh", False)
    if not isinstance(refresh, bool):
        raise ValueError("refresh must be a boolean")
    cache_url = urlparse(url)._replace(fragment="").geturl()

    async def load() -> Loaded[ReadPage]:
        return Loaded(await _load_read_page(cache_url, settings, prefer_markdown=prefer_markdown))

    entry = await _CONTENT_STATE.get().pages.get(
        cache_url, load, ttl=settings.docs_page_cache_ttl_seconds, refresh=refresh,
    )
    page = entry.value
    text = page.content
    total_chars = len(text)
    notices: list[str] = []
    if not offset and (section or query):
        offset, notices = await asyncio.to_thread(_locate_page_offset, page, section, query)
    safe_offset = min(offset, total_chars)
    end = min(safe_offset + max_chars, total_chars)
    if end < total_chars:
        end = _page_end(text, safe_offset, end)
    next_offset = end if end < total_chars else None
    payload: dict[str, Any] = {
        "url": url,
        "fetched_url": page.url,
        "title": page.title,
        "content": text[safe_offset:end],
        "offset": safe_offset,
        "next_offset": next_offset,
        "total_chars": total_chars,
        "truncated": next_offset is not None,
        "headings": [
            {"title": heading.title[:MAX_READ_HEADING_CHARS], "offset": heading.offset}
            for heading in page.headings[:MAX_READ_HEADINGS]
        ],
    }
    if notices:
        payload["notices"] = notices
    if prefer_markdown:
        payload.update({"language": page.language, "version": page.version or None, "edition": page.edition})
    return payload


def _page_end(text: str, start: int, end: int) -> int:
    window_start = max(start + 1, end - 500)
    for boundary in ("\n\n", "\n"):
        position = text.rfind(boundary, window_start, end)
        if position != -1:
            return position + len(boundary)
    return end


def _locate_page_offset(page: ReadPage, section: str, query: str) -> tuple[int, list[str]]:
    start, end = 0, len(page.content)
    if section:
        name = section.casefold()
        titles = [heading.title.casefold() for heading in page.headings]
        index = next((i for i, title in enumerate(titles) if title == name), None)
        if index is None:
            index = next((i for i, title in enumerate(titles) if name in title), None)
        if index is None:
            return 0, [f"Section not found: {section}"]
        selected = page.headings[index]
        start = selected.offset
        end = next((heading.offset for heading in page.headings[index + 1:] if heading.level <= selected.level), end)
    if query:
        match = re.compile(re.escape(query), re.I).search(page.content, start, end)
        if match is None:
            return start, ["Query text not found in the requested content."]
        start = match.start()
    return start, []


async def _load_read_page(url: str, settings: Settings, *, prefer_markdown: bool) -> ReadPage:
    allowed_hosts = DOCS_HOSTS if prefer_markdown else SITE_HOSTS
    fetch_url = _markdown_url(url) if prefer_markdown else url
    async with _client_for(settings) as client:
        try:
            text, content_type, final_url = await _fetch_text_with_client(
                client, fetch_url, allowed_hosts=allowed_hosts, max_bytes=MAX_DOWNLOAD_BYTES,
            )
        except httpx.HTTPStatusError as exc:
            if not prefer_markdown or fetch_url == url or exc.response.status_code != 404:
                raise
            text, content_type, final_url = await _fetch_text_with_client(
                client, url, allowed_hosts=allowed_hosts, max_bytes=MAX_DOWNLOAD_BYTES,
            )
    return await asyncio.to_thread(_prepare_read_page, text, content_type, final_url, prefer_markdown)


def _prepare_read_page(text: str, content_type: str, url: str, prefer_markdown: bool) -> ReadPage:
    if "html" in content_type.casefold():
        title, text = _strip_html(text, base_url=url)
    else:
        title = _extract_title(text.replace("\r\n", "\n"))
    text = _clean_content(text)
    headings = tuple(
        Heading(
            _inline_html_text(re.sub(r"[ \t]+#+[ \t]*$", "", match.group("title"))),
            start + match.start(),
            len(match.group("marker")),
        )
        for start, prose in _prose_chunks(text)
        for match in _HEADING_LINE.finditer(prose)
    )
    classification = _classify_document(_without_markdown_suffix(url), text) if prefer_markdown else ("", "", "")
    return ReadPage(title or _extract_title(text), text, url, headings, *classification)


_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\n(?P<body>.*?)\n---[ \t]*(?:\n|\Z)", re.S)
_FENCE_LINE = re.compile(r"(?m)^[ \t]*(?P<fence>`{3,}|~{3,})(?P<tail>[^\n]*)(?:\n|$)")


def _prose_chunks(text: str) -> Iterable[tuple[int, str]]:
    """Yield the text outside Markdown fences, with its original offsets."""
    start = 0
    opened = ""
    for match in _FENCE_LINE.finditer(text):
        fence, tail = match.group("fence", "tail")
        if not opened:
            if fence.startswith("`") and "`" in tail:
                continue
            yield start, text[start : match.start()]
            opened = fence
        elif fence.startswith(opened) and not tail.strip():
            start = match.end()
            opened = ""
    if not opened:
        yield start, text[start:]


def _extract_title(text: str) -> str:
    """Title from YAML frontmatter, then <title>, then the first H1."""
    frontmatter = _FRONTMATTER.match(text)
    if frontmatter:
        for line in frontmatter.group("body").splitlines():
            match = re.match(r"^title[ \t]*:[ \t]*(.+?)[ \t]*$", line)
            if match:
                value = match.group(1).strip().strip("'\"").strip()
                if value:
                    return value
        text = text[frontmatter.end() :]
    without_code = "\n".join(prose for _, prose in _prose_chunks(text))
    match = re.search(r"<title\b[^>]*>(.*?)</title>", without_code, re.I | re.S)
    if match and _inline_html_text(match.group(1)):
        return _inline_html_text(match.group(1))
    match = re.search(r"(?m)^[ \t]{0,3}#[ \t]+(.+?)[ \t]*#*[ \t]*$", without_code)
    if match:
        return _inline_html_text(match.group(1))
    match = re.search(r"<h1\b[^>]*>(.*?)</h1>", without_code, re.I | re.S)
    if match:
        return _inline_html_text(match.group(1))
    return ""


def _inline_html_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", html_lib.unescape(value)).strip()


_IMAGE_EXTENSIONS = r"(?:png|jpe?g|gif|webp|svg|bmp|ico|avif)"
_LINK_TARGET = r"\((?:[^()\n]|\([^()\n]*\))*\)"
_DOC_INDEX_HEADING = re.compile(
    r"(?mi)^[ \t]*>?[ \t]*#{0,6}[ \t]*\**Documentation Index\**[ \t]*\n"
    r"(?:[ \t]*>.*(?:\n|$))*"
)
_DOC_INDEX_LINES = re.compile(
    r"(?mi)^[ \t]*>?[ \t]*(?:Fetch the complete documentation index at:"
    r"|Use this file to discover all available pages)[^\n]*(?:\n|$)"
)
_MD_IMAGE = re.compile(r"!\[[^\]\n]*\]" + _LINK_TARGET)
_MD_IMAGE_LINK = re.compile(
    r"\[([^\]\n]*)\]\(\s*https?://[^\s()]+?\." + _IMAGE_EXTENSIONS
    + r"(?:\?[^\s()]*)?(?:\s+\"[^\"]*\")?\s*\)",
    re.I,
)
_EMPTY_LINK = re.compile(r"\[\s*\]" + _LINK_TARGET)
_IMAGE_REFERENCE = re.compile(
    r"(?mi)^[ \t]*\[[^\]\n]+\]:[ \t]*\S+?\." + _IMAGE_EXTENSIONS + r"(?:\?\S*)?[ \t]*(?:\n|$)"
)
_HTML_IMG = re.compile(r"<img\b[^>]*>", re.I | re.S)
# Site chrome that Mintlify appends to every page .md (currently only the
# "built and hosted on Mintlify" line). Matched as whole lines only, so prose
# that merely mentions Mintlify or "helpful" is kept.
_MINTLIFY_BOILERPLATE = re.compile(
    r"(?mi)^[ \t]*(?:"
    r"This documentation is built and hosted on \[?Mintlify\]?(?:\([^)\n]*\))?[^\n]*"
    r"|(?:Powered|Built) (?:by|with) \[?Mintlify\]?(?:\([^)\n]*\))?[ \t.]*"
    r"|Was this page helpful\??(?:[ \t]*(?:Yes|No))*"
    r"|(?:Suggest edits|Raise issue|Edit this page)(?:[ \t]*(?:Suggest edits|Raise issue))*"
    r")[ \t]*$\n?"
)
_EMPTY_FRAME = re.compile(r"<Frame\b[^>]*>\s*</Frame>", re.I)
_BARE_IMAGE_URL = re.compile(
    r"https?://[^\s<>()\[\]\"']+?\." + _IMAGE_EXTENSIONS
    + r"(?:\?[^\s<>()\[\]\"']*)?(?=[\s<>()\[\]\"']|$)",
    re.I,
)


def _clean_content(text: str) -> str:
    """Remove page chrome and images while preserving fenced examples."""
    text = text.replace("\r\n", "\n")
    parts: list[str] = []
    cursor = 0
    for start, prose in _prose_chunks(text):
        parts.extend((text[cursor:start], _clean_prose(prose)))
        cursor = start + len(prose)
    parts.append(text[cursor:])
    return "".join(parts).strip()


def _clean_prose(text: str) -> str:
    text = _DOC_INDEX_HEADING.sub("", text)
    text = _DOC_INDEX_LINES.sub("", text)
    text = _MINTLIFY_BOILERPLATE.sub("", text)
    text = _MD_IMAGE.sub("", text)
    text = _MD_IMAGE_LINK.sub(lambda match: match.group(1), text)
    text = _EMPTY_LINK.sub("", text)
    text = _IMAGE_REFERENCE.sub("", text)
    text = _HTML_IMG.sub("", text)
    text = _EMPTY_FRAME.sub("", text)
    text = _BARE_IMAGE_URL.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def _http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.docs_timeout_seconds,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "DifyOfficialContentMCP/0.2"},
    )


async def _fetch_text_with_client(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowed_hosts: set[str],
    max_bytes: int,
) -> tuple[str, str, str]:
    for attempt in range(3):
        delay = 0.25 * 2 ** attempt
        try:
            return await _fetch_text_once(client, url, allowed_hosts=allowed_hosts, max_bytes=max_bytes)
        except httpx.TransportError:
            if attempt == 2:
                raise
        except httpx.HTTPStatusError as exc:
            if attempt == 2 or exc.response.status_code not in {429, 502, 503, 504}:
                raise
            delay = max(delay, _retry_after_seconds(exc.response.headers.get("Retry-After")))
        await asyncio.sleep(delay)
    raise AssertionError("unreachable")


def _retry_after_seconds(value: str | None) -> float:
    if not value:
        return 0.0
    if value.isascii() and value.isdecimal():
        try:
            seconds = float(value)
            return seconds if math.isfinite(seconds) else 0.0
        except ValueError:
            return 0.0
    try:
        retry_at = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return 0.0
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


async def _fetch_text_once(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowed_hosts: set[str],
    max_bytes: int,
) -> tuple[str, str, str]:
    current_url = url
    for _ in range(MAX_REDIRECTS + 1):
        try:
            _validate_url(current_url, allowed_hosts)
        except ValueError as exc:
            raise OfficialContentError("OFFICIAL_CONTENT_UNSAFE_URL", str(exc)) from exc
        async with client.stream("GET", current_url) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    response.raise_for_status()
                try:
                    current_url = urljoin(str(response.url), location)
                except ValueError as exc:
                    raise OfficialContentError("OFFICIAL_CONTENT_UNSAFE_URL", "invalid redirect URL") from exc
                continue
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if not _is_text_content(content_type):
                raise OfficialContentError("OFFICIAL_CONTENT_UNREADABLE", "official content URL did not return readable text")
            try:
                content_length = int(response.headers.get("content-length", "0"))
            except ValueError:
                content_length = 0
            if content_length > max_bytes:
                raise OfficialContentError("OFFICIAL_CONTENT_TOO_LARGE", "official content response exceeds size limit")
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                if len(buffer) + len(chunk) > max_bytes:
                    raise OfficialContentError("OFFICIAL_CONTENT_TOO_LARGE", "official content response exceeds size limit")
                buffer.extend(chunk)
            text = buffer.decode(response.encoding or "utf-8", errors="replace")
            return text, content_type, str(response.url)
    raise OfficialContentError("OFFICIAL_CONTENT_REDIRECT_ERROR", "too many redirects from official content URL")


def _resolve_sources(source: str) -> list[str]:
    aliases = {
        "auto": list(DOCS_FULL_URLS),
        "community": ["official_docs_community"],
        "cloud": ["official_docs_community"],
        "enterprise": ["official_docs_enterprise"],
    }
    if source in DOCS_FULL_URLS:
        return [source]
    if source in aliases:
        return aliases[source]
    raise ValueError(
        "source must be auto, official_docs_community, or official_docs_enterprise"
    )


def _filter_site_urls(urls: list[str], *, language: str, section: str) -> list[str]:
    if language not in {"auto", "en", "zh", "ja", "ko"}:
        raise ValueError("language must be auto, en, zh, ja, or ko")
    normalized_section = section.strip().strip("/").casefold()
    filtered: list[str] = []
    for url in urls:
        path = urlparse(url).path.strip("/")
        parts = [part for part in path.split("/") if part]
        detected_language = parts[0] if parts and parts[0] in {"zh", "ja", "ko"} else "en"
        content_parts = parts[1:] if detected_language != "en" else parts
        if language != "auto" and detected_language != language:
            continue
        if normalized_section and not "/".join(content_parts).casefold().startswith(
            normalized_section
        ):
            continue
        filtered.append(url)
    return filtered


def _validate_url(url: str, allowed_hosts: set[str]) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("only HTTPS Dify official URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("URL user information is not allowed")
    if parsed.hostname not in allowed_hosts:
        raise ValueError("only Dify official hosts are allowed")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid URL port") from exc
    if port not in {None, 443}:
        raise ValueError("only the standard HTTPS port is allowed")


def _is_allowed(url: str, allowed_hosts: set[str]) -> bool:
    try:
        _validate_url(url, allowed_hosts)
    except ValueError:
        return False
    return True


def _is_text_content(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().casefold()
    return (
        not media_type
        or media_type.startswith("text/")
        or media_type in {"application/json", "application/xml", "application/xhtml+xml"}
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )


def _markdown_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path
    if path.endswith((".md", ".txt", ".json", ".xml")):
        return url
    if path.endswith("/"):
        path = path[:-1]
    return parsed._replace(path=f"{path}.md").geturl()


def _without_markdown_suffix(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.path.endswith(".md"):
        return url
    return parsed._replace(path=parsed.path[:-3]).geturl()


def _normalize(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value).casefold().strip()
    return value if normalized == value else normalized


def _make_snippet(
    content: str,
    phrase: str,
    terms: list[str],
    width: int = 420,
    *,
    patterns: dict[str, re.Pattern[str]] | None = None,
) -> str:
    """Pick the window that covers the most distinct query terms.

    ``terms`` should be ordered rarest first; candidate windows start around the
    occurrences of the phrase or of the rarest term.
    """
    folded = content.casefold()
    patterns = patterns or {term: _term_pattern(term) for term in terms}
    occurrences = {
        term: [match.start() for _, match in zip(range(50), patterns[term].finditer(folded))]
        for term in terms
        if term in patterns
    }
    candidates: list[int] = []
    if phrase:
        position = folded.find(phrase)
        if position >= 0:
            candidates.append(position)
    for term in terms:
        if occurrences.get(term):
            candidates.extend(occurrences[term])
            break
    if not candidates:
        firsts = [positions[0] for positions in occurrences.values() if positions]
        candidates = [min(firsts, default=0)]

    def coverage(center: int) -> int:
        low, high = center - width // 3, center - width // 3 + width
        return sum(
            1 for positions in occurrences.values() if any(low <= p < high for p in positions)
        )

    position = max(candidates, key=lambda candidate: (coverage(candidate), -candidate))
    start = max(0, position - width // 3)
    end = min(len(content), start + width)
    snippet = re.sub(r"\s+", " ", content[start:end]).strip()
    if start:
        snippet = f"…{snippet}"
    if end < len(content):
        snippet = f"{snippet}…"
    return snippet


def _title_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return "Dify"
    parts = [part for part in path.split("/") if part]
    if parts and parts[0] in {"zh", "ja", "ko"}:
        parts = parts[1:]
    slug = parts[-1] if parts else "Dify"
    return re.sub(r"[-_]+", " ", slug).strip().title() or "Dify"


def _dedupe_documents(documents: list[Document]) -> list[Document]:
    seen: set[str] = set()
    output: list[Document] = []
    for document in documents:
        if document.url in seen:
            continue
        seen.add(document.url)
        output.append(document)
    return output


def _dedupe_references(references: list[PageReference]) -> list[PageReference]:
    seen: set[str] = set()
    output: list[PageReference] = []
    for reference in references:
        if reference.url in seen:
            continue
        seen.add(reference.url)
        output.append(reference)
    return output


def _dedupe_urls(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        output.append(url)
    return output


class _HTMLTextExtractor(HTMLParser):
    IGNORED_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer"}
    BLOCK_TAGS = {"article", "div", "li", "main", "p", "section", "table"}
    HEADINGS = {f"h{level}": "#" * level for level in range(1, 7)}

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.parts: list[str] = []
        self.main_parts: list[str] = []
        self.title_parts: list[str] = []
        self._ignored_depth = 0
        self._main_depth = 0
        self._in_title = False
        self._code: list[str] | None = None
        self._cell_count = 0
        self._link: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.IGNORED_TAGS:
            self._ignored_depth += 1
        if self._ignored_depth:
            return
        if self._code is not None:
            if tag == "br":
                self._code.append("\n")
            return
        if tag == "title":
            self._in_title = True
        elif tag == "pre":
            self._code = []
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            url = self._link_url(href)
            if url:
                self._link = url, []
        elif tag == "tr":
            self._cell_count = 0
            self._append("\n")
        elif tag in {"td", "th"}:
            if self._cell_count:
                self._append(" | ")
            self._cell_count += 1
        elif tag == "br":
            self._append("\n")
        elif tag in self.HEADINGS:
            self._append(f"\n\n{self.HEADINGS[tag]} ")
        elif tag in self.BLOCK_TAGS:
            if tag == "main":
                self._main_depth += 1
            self._append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if self._ignored_depth:
            if tag in self.IGNORED_TAGS:
                self._ignored_depth -= 1
            return
        if self._code is not None:
            if tag == "pre":
                self._finish_code()
            return
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._link is not None:
            self._finish_link()
        elif tag in self.BLOCK_TAGS or tag in self.HEADINGS:
            self._append("\n\n")
            if tag == "main" and self._main_depth:
                self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        if self._code is not None:
            self._code.append(data)
        elif self._in_title:
            self.title_parts.append(data)
        else:
            self._append(re.sub(r"\s+", " ", data))

    def _append(self, value: str) -> None:
        if self._link is not None:
            self._link[1].append(value)
            return
        self.parts.append(value)
        if self._main_depth:
            self.main_parts.append(value)

    def _finish_code(self) -> None:
        assert self._code is not None
        raw = "".join(self._code)
        self._code = None
        fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", raw)), default=0))
        if not raw.endswith("\n"):
            raw += "\n"
        self._append(f"\n\n{fence}\n{raw}{fence}\n\n")

    def _finish_link(self) -> None:
        assert self._link is not None
        url, parts = self._link
        self._link = None
        label = re.sub(r"\s+", " ", "".join(parts)).strip()
        if label:
            self._append(f"[{label}]({url})")

    def _link_url(self, href: str) -> str:
        if not href or href.startswith("#"):
            return ""
        try:
            url = urljoin(self.base_url, href.strip())
            if urlparse(url).scheme not in {"", "http", "https"}:
                return ""
        except ValueError:
            return ""
        return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")

    def close(self) -> None:
        super().close()
        if self._code is not None:
            self._finish_code()
        if self._link is not None:
            self._finish_link()


def _strip_html(html: str, *, base_url: str = "") -> tuple[str, str]:
    parser = _HTMLTextExtractor(base_url)
    parser.feed(html)
    parser.close()
    text = "".join(parser.main_parts or parser.parts).strip()
    title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip() or _extract_title(text)
    return title, text

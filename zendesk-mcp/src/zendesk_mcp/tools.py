from __future__ import annotations

import base64
import copy
import fcntl
import json
import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse
from uuid import uuid4
from weakref import WeakValueDictionary

from requests.exceptions import Timeout

from .client import ZendeskApiError, ZendeskClient, _is_allowed_attachment_url, _oauth_provider
from .mcp_schema import (
    DEFAULT_MAX_TEXT_CHARS, MAX_ATTACHMENT_BYTES, MAX_TEXT_CHARS, MAX_TOTAL_ATTACHMENT_BYTES,
    PRIORITY_VALUES, STATUS_VALUES, TYPE_VALUES,
)
from .oauth import OAuthError
from .settings import Settings, get_settings
from .transport import remaining_time, request_deadline


logger = logging.getLogger(__name__)

FORBIDDEN_COMMENT_KEYS = {
    "comment",
    "public",
    "body",
    "html_body",
    "plain_body",
    "comment_body",
    "uploads",
    "upload",
    "attachment",
    "attachments",
}
FORBIDDEN_INTERNAL_NOTE_KEYS = FORBIDDEN_COMMENT_KEYS - {"body"}

_CacheKey = tuple[tuple[Settings, str, int | None], str]
_CACHE_LOCK = threading.Lock()
_CACHE: dict[_CacheKey, tuple[float, str | None, dict[str, Any]]] = {}
_CACHE_LOAD_LOCKS: WeakValueDictionary[_CacheKey, threading.Lock] = WeakValueDictionary()
_AUDIT_LOCK = threading.Lock()
_TICKET_READS = ThreadPoolExecutor(max_workers=16, thread_name_prefix="zendesk-ticket")
_ATTACHMENT_WORKERS = 4
_ATTACHMENT_DOWNLOADS = ThreadPoolExecutor(max_workers=_ATTACHMENT_WORKERS, thread_name_prefix="zendesk-attachment")
_TEXT_ATTACHMENT_TYPES = {"application/json", "application/xml", "application/x-yaml"}
_TEXT_ATTACHMENT_SUFFIXES = {".log", ".txt", ".json", ".yaml", ".yml", ".csv", ".md", ".conf", ".ini"}


def handle_tool_call(name: str, arguments: dict[str, Any], *, settings: Optional[Settings] = None) -> dict[str, Any]:
    settings = settings or get_settings()
    handlers: dict[str, Callable[[dict[str, Any], Settings], dict[str, Any]]] = {
        "get_ticket": _get_ticket,
        "list_tickets": _list_tickets,
        "search_tickets": _search_tickets,
        "get_ticket_comments": _get_ticket_comments,
        "get_ticket_conversation_log": _get_ticket_conversation_log,
        "list_attachments": _list_attachments,
        "download_attachment": _download_attachment,
        "get_user": _get_user,
        "get_organization": _get_organization,
        "list_views": _list_views,
        "get_view_tickets": _get_view_tickets,
        "list_groups": _list_groups,
        "search_help_center": _search_help_center,
        "get_article": _get_article,
        "add_internal_note": _add_internal_note,
        "update_ticket_status": _update_ticket_status,
        "update_ticket_metadata": _update_ticket_metadata,
        "zendesk_auth_status": _zendesk_auth_status,
        "zendesk_auth_start": _zendesk_auth_start,
        "zendesk_auth_complete": _zendesk_auth_complete,
    }
    handler = None if name in settings.disabled_tool_set else handlers.get(name)
    if not handler:
        return _failure("UNKNOWN_TOOL", f"unknown tool: {name}")
    try:
        with request_deadline(settings.request_timeout_seconds):
            return handler(arguments or {}, settings)
    except ZendeskApiError as e:
        return _failure("ZENDESK_API_ERROR", e.message, status_code=e.status_code, detail=e.detail)
    except (Timeout, TimeoutError):
        return _failure("ZENDESK_API_ERROR", "Zendesk tool deadline exceeded", status_code=0, detail="")
    except OAuthError as e:
        return _failure("ZENDESK_OAUTH_ERROR", str(e))
    except ValueError as e:
        return _failure("BAD_ARGUMENTS", str(e))


def _oauth_or_failure(settings: Settings):
    if not settings.uses_oauth:
        return None, _failure(
            "OAUTH_DISABLED",
            f"ZENDESK_AUTH_MODE is {settings.zendesk_auth_mode}; OAuth login is not used",
        )
    if not settings.zendesk_subdomain or not settings.zendesk_oauth_file:
        return None, _failure("OAUTH_NOT_CONFIGURED", "ZENDESK_SUBDOMAIN and ZENDESK_OAUTH_FILE are required")
    return _oauth_provider(settings), None


def _zendesk_auth_status(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if not settings.uses_oauth:
        return _success(auth_mode=settings.zendesk_auth_mode)
    provider, failure = _oauth_or_failure(settings)
    if failure:
        return failure
    return _success(auth_mode="oauth", **provider.status())


def _zendesk_auth_start(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    provider, failure = _oauth_or_failure(settings)
    if failure:
        return failure
    started = provider.start_authorization()
    return _success(
        **started,
        instructions=(
            "Open authorization_url in a browser, sign in with the Zendesk account this MCP should act as, "
            "and allow access. The browser then goes to http://127.0.0.1:8765/callback?code=...; that page "
            "may fail to load, which is expected. Copy the full address from the address bar and call "
            "zendesk_auth_complete with it as callback_url within 10 minutes."
        ),
    )


def _zendesk_auth_complete(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    provider, failure = _oauth_or_failure(settings)
    if failure:
        return failure
    authorized = provider.complete_authorization(args.get("callback_url", ""))
    # Records who the MCP now acts as; no code or token is written.
    audit_id = _write_audit(
        settings,
        {"action": "zendesk_oauth_authorized", "zendesk_user_id": authorized["user_id"]},
    )
    return _success(**authorized, audit_id=audit_id)


def _get_ticket(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    ticket_id = _required_int(args, "ticket_id")
    compact = args.get("compact", True)
    include_context = args.get("include_context", False)
    include_comments = bool(args.get("include_comments"))
    include_conversation = bool(args.get("include_conversation_log"))
    include_files = bool(args.get("include_attachment_files"))
    if include_files:
        max_files = _bounded_int(args.get("max_attachment_files", 8), "max_attachment_files", minimum=1, maximum=20)
        max_total = _bounded_int(
            args.get("max_total_attachment_bytes", MAX_TOTAL_ATTACHMENT_BYTES),
            "max_total_attachment_bytes", minimum=1, maximum=MAX_TOTAL_ATTACHMENT_BYTES,
        )
        max_text_chars = _max_text_chars(args)

    client = ZendeskClient(settings)
    ticket_options = {"include_context": True} if include_context else {}
    data = client.get_ticket(ticket_id, **ticket_options).copy()
    ticket = data.get("ticket") or {}
    if include_context:
        data["context"] = _ticket_context(ticket, data)
        if compact:
            for key in ("users", "organizations", "groups"):
                data.pop(key, None)
    if compact and isinstance(data.get("ticket"), dict):
        data["ticket"] = _compact_ticket(ticket)

    need_comments = include_comments or include_files
    need_conversation = include_conversation or include_files
    comments_page, conversation = {}, {}
    if need_comments and need_conversation:
        comments_task = _TICKET_READS.submit(copy_context().run, client.get_ticket_comments, ticket_id)
        conversation_task = _TICKET_READS.submit(
            copy_context().run, _cached_conversation_log, ticket_id, args, settings, ticket=ticket,
        )
        try:
            comments_page = comments_task.result(timeout=remaining_time())
            conversation = conversation_task.result(timeout=remaining_time())
        finally:
            comments_task.cancel()
            conversation_task.cancel()
    elif need_comments:
        comments_page = client.get_ticket_comments(ticket_id)
    elif need_conversation:
        conversation = _cached_conversation_log(ticket_id, args, settings, ticket=ticket)

    comments = comments_page.get("comments") or []
    if need_comments:
        data["comments_has_more"] = _comments_has_more(comments_page, page=1, per_page=100)
    if include_comments:
        data["comments"] = [_compact_comment(comment) for comment in comments] if compact else comments
    if include_conversation:
        data["conversation_log"] = _compact_conversation(conversation) if compact else conversation
    if not include_files:
        return _success(data=data)

    events = _conversation_events(conversation)
    attachments = _dedupe_attachments([*_attachments_from_comments(comments), *_attachments_from_conversation_events(events)])
    files, media, errors = _download_ticket_attachments(
        attachments[:max_files], settings, max_total=max_total, max_text_chars=max_text_chars,
    )
    data["attachment_files"] = files
    data["attachment_file_count"] = len(files)
    data["attachment_file_total"] = len(attachments)
    if errors:
        data["attachment_file_errors"] = errors
    return _success(data=data, _attachment_files=media)


def _download_ticket_attachments(
    attachments: list[dict[str, Any]], settings: Settings, *, max_total: int, max_text_chars: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    pending = deque(attachment for attachment in attachments if attachment.get("content_url"))
    files, media, errors = [], [], []
    remaining = max_total
    per_file = min(settings.download_max_bytes, MAX_ATTACHMENT_BYTES)
    budget_error = f"total attachment byte budget exceeded (max_total_attachment_bytes={max_total})"
    while pending:
        batch = []
        available = remaining
        # Reserve bytes before starting concurrent streams. Unknown sizes reserve up to the per-file limit.
        while pending and len(batch) < _ATTACHMENT_WORKERS:
            attachment = pending[0]
            file_name = str(attachment.get("file_name") or "attachment")
            size = attachment.get("size")
            size = size if type(size) is int and size > 0 else None
            if not remaining or (size is not None and size > remaining):
                if not batch:
                    errors.append({"file_name": file_name, "error": budget_error})
                    pending.clear()
                break
            if size is not None and size > per_file:
                pending.popleft()
                errors.append({"file_name": file_name, "error": f"attachment exceeds max_bytes={per_file}"})
                continue
            wanted = size or per_file
            if batch and wanted > available:
                break
            limit = min(wanted, available)
            available -= limit
            pending.popleft()
            task = _ATTACHMENT_DOWNLOADS.submit(
                copy_context().run, _download_attachment, {
                    "content_url": attachment["content_url"],
                    "file_name": attachment.get("file_name"),
                    "max_bytes": limit,
                    "max_text_chars": max_text_chars,
                }, settings,
            )
            batch.append((task, file_name, limit, size is None and limit < per_file))
        try:
            for task, file_name, limit, limited_by_budget in batch:
                try:
                    result = task.result(timeout=remaining_time())
                except (ZendeskApiError, ValueError) as exc:
                    if isinstance(exc, ZendeskApiError) and exc.status_code in {0, 413}:
                        # A partial stream may already have used its reservation.
                        remaining -= limit
                    if isinstance(exc, ZendeskApiError) and exc.status_code == 413 and limited_by_budget:
                        errors.append({"file_name": file_name, "error": budget_error})
                        pending.clear()
                    else:
                        errors.append({"file_name": file_name, "error": str(exc)})
                    continue
                if result["success"]:
                    item = result["data"]
                    remaining -= item["size"]
                    files.append(item)
                    media.extend(result.get("_attachment_files", []))
                else:
                    errors.append({"file_name": file_name, "error": result["error"]})
        finally:
            for task, *_ in batch:
                task.cancel()
    return files, media, errors


def _list_tickets(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    data = ZendeskClient(settings).list_tickets(
        status=args.get("status"),
        assignee_id=_optional_int(args, "assignee_id"),
        page=_page(args),
        per_page=_per_page(args),
        sort_by=str(args.get("sort_by") or "updated_at"),
        sort_order=str(args.get("sort_order") or "desc"),
    )
    return _success(data=_compact_ticket_list(data) if args.get("compact", True) else data)


def _search_tickets(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    query = _required_str(args, "query")
    data = ZendeskClient(settings).search_tickets(
        query=query,
        page=_page(args),
        per_page=_per_page(args),
        sort_by=str(args.get("sort_by") or "updated_at"),
        sort_order=str(args.get("sort_order") or "desc"),
    )
    return _success(data=_compact_ticket_list(data) if args.get("compact", True) else data)


def _get_ticket_comments(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    ticket_id = _required_int(args, "ticket_id")
    client = ZendeskClient(settings)
    page = _page(args)
    per_page = _per_page(args, default=100)
    compact = args.get("compact", True)
    data = client.get_ticket_comments(ticket_id, page=page, per_page=per_page)
    data = _compact_comments_page(data) if compact else data.copy()
    data["comments_has_more"] = _comments_has_more(data, page=page, per_page=per_page)
    if args.get("include_conversation_log"):
        conversation = _cached_conversation_log(ticket_id, args, settings)
        data["conversation_log"] = _compact_conversation(conversation) if compact else conversation
    return _success(data=data)


def _get_ticket_conversation_log(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    ticket_id = _required_int(args, "ticket_id")
    data = _cached_conversation_log(ticket_id, args, settings)
    return _success(data=_compact_conversation(data) if args.get("compact", True) else data)


def _list_attachments(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    ticket_id = _required_int(args, "ticket_id")
    client = ZendeskClient(settings)
    warnings: list[str] = []
    attachments: list[dict[str, Any]] = []
    after = _optional_str(args, "conversation_after") or _optional_str(args, "after")
    if after is None:
        comments = client.get_ticket_comments(ticket_id).get("comments", [])
        attachments.extend(_attachments_from_comments(comments))
    include_conversation_log = bool(args.get("include_conversation_log", True))
    conversation_meta: dict[str, Any] = {"has_more": False, "after_cursor": None}
    if include_conversation_log:
        try:
            conversation = _cached_conversation_log(ticket_id, args, settings)
            events = _conversation_events(conversation)
            attachments.extend(_attachments_from_conversation_events(events))
            raw_meta = conversation.get("meta") or conversation.get("conversation_log", {}).get("meta") or {}
            conversation_meta = {
                "has_more": bool(raw_meta.get("has_more")),
                "after_cursor": raw_meta.get("after_cursor"),
            }
        except ZendeskApiError as e:
            warnings.append(f"conversation_log skipped: {e.message}")
    return _success(
        data={
            "ticket_id": ticket_id,
            "attachments": _dedupe_attachments(attachments),
            "conversation_log_included": include_conversation_log,
            "meta": conversation_meta,
            "warnings": warnings,
        }
    )


def _download_attachment(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    content_url = _required_str(args, "content_url")
    if not _is_allowed_attachment_url(content_url, settings):
        return _failure(
            "BAD_ATTACHMENT_URL",
            "download_attachment only accepts same-subdomain Zendesk attachment URLs",
        )
    max_bytes = _bounded_int(
        args.get("max_bytes", min(settings.download_max_bytes, MAX_ATTACHMENT_BYTES)),
        "max_bytes", minimum=1, maximum=min(settings.download_max_bytes, MAX_ATTACHMENT_BYTES),
    )
    max_text_chars = _max_text_chars(args)
    file_name = _optional_str(args, "file_name") or _file_name_from_url(content_url)
    downloaded = ZendeskClient(settings).download_attachment(content_url, max_bytes=max_bytes)
    content = downloaded["content"]
    content_type = downloaded.get("content_type") or "application/octet-stream"
    data = {"content_url": content_url, "file_name": file_name, "content_type": content_type, "size": len(content)}
    mime_type = content_type.split(";", 1)[0].strip().lower()
    suffix = Path(file_name).suffix.lower()
    if mime_type.startswith("text/") or mime_type in _TEXT_ATTACHMENT_TYPES or suffix in _TEXT_ATTACHMENT_SUFFIXES:
        text = content.decode("utf-8", errors="replace")
        data.update(encoding="utf-8", text=text[:max_text_chars], truncated=len(text) > max_text_chars, total_chars=len(text))
        return _success(data=data)
    encoded = base64.b64encode(content).decode("ascii")
    data["encoding"] = "base64"
    media = {**data, "data_base64": encoded}
    if args.get("include_base64_in_json", False):
        data["data_base64"] = encoded
    return _success(data=data, _attachment_files=[media])


def _max_text_chars(args: dict[str, Any]) -> int:
    return _bounded_int(args.get("max_text_chars", DEFAULT_MAX_TEXT_CHARS), "max_text_chars", minimum=1, maximum=MAX_TEXT_CHARS)


def _get_user(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return _success(data=ZendeskClient(settings).get_user(_required_int(args, "user_id")))


def _get_organization(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return _success(data=ZendeskClient(settings).get_organization(_required_int(args, "organization_id")))


def _list_views(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    data = _cached_read("list_views", {}, settings, lambda: ZendeskClient(settings).list_views())
    return _success(data=data)


def _get_view_tickets(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    data = ZendeskClient(settings).get_view_tickets(
        _required_int(args, "view_id"),
        page=_page(args),
        per_page=_per_page(args),
    )
    return _success(data=_compact_ticket_list(data) if args.get("compact", True) else data)


def _list_groups(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    data = _cached_read("list_groups", {}, settings, lambda: ZendeskClient(settings).list_groups())
    return _success(data=data)


def _search_help_center(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    cache_args = {
        "query": _required_str(args, "query"),
        "locale": str(args.get("locale") or "zh-cn"),
        "page": _page(args),
        "per_page": _per_page(args),
    }
    data = _cached_read(
        "search_help_center",
        cache_args,
        settings,
        lambda: ZendeskClient(settings).search_help_center(**cache_args),
    )
    return _success(data=data)


def _get_article(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    cache_args = {
        "article_id": _required_int(args, "article_id"),
        "locale": str(args.get("locale") or "zh-cn"),
    }
    data = _cached_read(
        "get_article",
        cache_args,
        settings,
        lambda: ZendeskClient(settings).get_article(cache_args["article_id"], locale=cache_args["locale"]),
    )
    return _success(data=data)


def _cached_conversation_log(
    ticket_id: int,
    args: dict[str, Any],
    settings: Settings,
    *,
    ticket: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    page_size = _bounded_int(
        args.get("conversation_page_size", args.get("page_size", 100)),
        "conversation_page_size", minimum=1, maximum=100,
    )
    after = _optional_str(args, "conversation_after") or _optional_str(args, "after")
    force_refresh = bool(args.get("force_refresh", False))
    cache_version = _optional_str(args, "ticket_updated_at") or _optional_str(args, "conversation_cache_version")
    if ticket and ticket.get("updated_at"):
        cache_version = str(ticket["updated_at"])
    client = ZendeskClient(settings)
    if cache_version is None and ticket is None and not force_refresh:
        current = client.get_ticket(ticket_id).get("ticket") or {}
        cache_version = str(current["updated_at"]) if current.get("updated_at") else None
    return _cached_read(
        "get_ticket_conversation_log",
        {"page_size": page_size, "after": after},
        settings,
        lambda: client.get_ticket_conversation_log(ticket_id, page_size=page_size, after=after),
        force_refresh=force_refresh, resource_id=ticket_id, version=cache_version,
    )


def _update_ticket_status(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    explicit = str(args.get("explicit_user_status_request") or "").strip()
    if not explicit:
        return _failure(
            "EXPLICIT_STATUS_REQUEST_REQUIRED",
            "update_ticket_status requires explicit_user_status_request copied from the user's status-change request",
        )
    ticket_id = _required_int(args, "ticket_id")
    status = _required_str(args, "status")
    if status not in STATUS_VALUES:
        return _failure("BAD_STATUS", f"status must be one of: {', '.join(STATUS_VALUES)}")
    if _contains_forbidden_comment_key(args):
        return _failure("COMMENT_FIELDS_FORBIDDEN", "status updates cannot include comments or attachments")

    dry_run = bool(args.get("dry_run", True))
    confirm = bool(args.get("confirm", False))
    if not dry_run and not confirm:
        return _failure("CONFIRM_REQUIRED", "set confirm=true to execute a non-dry-run status update")
    if status == "solved" and not dry_run and not bool(args.get("confirm_solve", False)):
        return _failure("CONFIRM_SOLVE_REQUIRED", "solved status requires confirm_solve=true")

    client = ZendeskClient(settings)
    current = client.get_ticket(ticket_id).get("ticket", {})
    stale = _stale_snapshot(args, current)
    if stale:
        return stale
    before_status = current.get("status")
    diff = {"status": {"before": before_status, "after": status}}
    payload = {
        "action": "update_ticket_status",
        "ticket_id": ticket_id,
        "dry_run": dry_run,
        "actor": str(args.get("actor") or "unknown"),
        "explicit_user_request": explicit,
        "diff": diff,
        "before": _ticket_snapshot(current),
    }
    if dry_run or before_status == status:
        payload["after"] = {"status": status, "updated_at": current.get("updated_at")}
        payload["skipped"] = before_status == status
        return _success(**payload)

    updated = client.update_ticket(
        ticket_id, {"status": status, "safe_update": True, "updated_stamp": current.get("updated_at")},
    ).get("ticket", {})
    payload["after"] = _ticket_snapshot(updated)
    payload["audit_id"] = _write_audit(settings, payload)
    return _success(**payload)


def _add_internal_note(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    explicit = str(args.get("explicit_user_internal_note_request") or "").strip()
    if not explicit:
        return _failure(
            "EXPLICIT_INTERNAL_NOTE_REQUEST_REQUIRED",
            "add_internal_note requires explicit_user_internal_note_request copied from the user's internal-note request",
        )
    if _contains_forbidden_internal_note_key(args):
        return _failure("PUBLIC_COMMENT_FORBIDDEN", "internal notes cannot include public comments or attachments")

    ticket_id = _required_int(args, "ticket_id")
    body = _required_str(args, "body")
    dry_run = bool(args.get("dry_run", True))
    confirm = bool(args.get("confirm", False))
    if not dry_run and not confirm:
        return _failure("CONFIRM_REQUIRED", "set confirm=true to execute a non-dry-run internal note")

    client = ZendeskClient(settings)
    current = client.get_ticket(ticket_id).get("ticket", {})
    stale = _stale_snapshot(args, current)
    if stale:
        return stale

    payload = {
        "action": "add_internal_note",
        "ticket_id": ticket_id,
        "dry_run": dry_run,
        "actor": str(args.get("actor") or "unknown"),
        "explicit_user_request": explicit,
        "body_preview": _text_preview(body),
        "before": _ticket_snapshot(current),
    }
    if dry_run:
        payload["after"] = {"preview": True}
        return _success(**payload)

    updated = client.add_internal_note(ticket_id, body).get("ticket", {})
    payload["after"] = _ticket_snapshot(updated)
    payload["audit_id"] = _write_audit(settings, payload)
    return _success(**payload)


def _update_ticket_metadata(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if _contains_forbidden_comment_key(args):
        return _failure("COMMENT_FIELDS_FORBIDDEN", "metadata updates cannot include comments or attachments")
    explicit = str(args.get("explicit_user_metadata_request") or "").strip()
    if not explicit:
        return _failure(
            "EXPLICIT_METADATA_REQUEST_REQUIRED",
            "update_ticket_metadata requires explicit_user_metadata_request copied from the user's metadata-change request",
        )
    ticket_id = _required_int(args, "ticket_id")
    dry_run = bool(args.get("dry_run", True))
    confirm = bool(args.get("confirm", False))
    if not dry_run and not confirm:
        return _failure("CONFIRM_REQUIRED", "set confirm=true to execute a non-dry-run metadata update")

    fields = _metadata_fields(args, settings)
    requested_tags = _updated_tags({}, args)
    if not fields and requested_tags is None:
        return _failure("NO_METADATA_FIELDS", "no supported metadata fields were provided")

    client = ZendeskClient(settings)
    current = client.get_ticket(ticket_id).get("ticket", {})
    stale = _stale_snapshot(args, current)
    if stale:
        return stale

    diff = _metadata_diff(current, args)
    updated_tags = _updated_tags(current, args)
    if updated_tags is not None:
        fields["tags"] = updated_tags
    payload = {
        "action": "update_ticket_metadata",
        "ticket_id": ticket_id,
        "dry_run": dry_run,
        "actor": str(args.get("actor") or "unknown"),
        "explicit_user_request": explicit,
        "diff": diff,
        "before": _ticket_snapshot(current),
        "fields": fields,
    }
    if dry_run:
        payload["after"] = {"preview": True}
        return _success(**payload)

    update_fields = {
        **fields,
        "safe_update": True,
        "updated_stamp": current.get("updated_at"),
    }
    updated = client.update_ticket(ticket_id, update_fields).get("ticket", {})
    payload["after"] = _ticket_snapshot(updated)
    payload["audit_id"] = _write_audit(settings, payload)
    return _success(**payload)


def _metadata_fields(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if "priority" in args and args.get("priority") is not None:
        priority = str(args["priority"])
        if priority not in PRIORITY_VALUES:
            raise ValueError(f"priority must be one of: {', '.join(PRIORITY_VALUES)}")
        fields["priority"] = priority
    if "type" in args and args.get("type") is not None:
        ticket_type = str(args["type"])
        if ticket_type not in TYPE_VALUES:
            raise ValueError(f"type must be one of: {', '.join(TYPE_VALUES)}")
        fields["type"] = ticket_type
    if args.get("assignee_id") is not None:
        fields["assignee_id"] = _required_int(args, "assignee_id")
    if args.get("group_id") is not None:
        fields["group_id"] = _required_int(args, "group_id")
    custom_fields = args.get("custom_fields") or []
    if custom_fields:
        fields["custom_fields"] = _validate_custom_fields(custom_fields, settings)
    return fields


def _validate_custom_fields(value: Any, settings: Settings) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("custom_fields must be an array")
    allowed = settings.custom_field_id_set
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("custom_fields items must be objects")
        field_id = str(item.get("id") or "").strip()
        if not field_id:
            raise ValueError("custom field id is required")
        if "*" not in allowed and field_id not in allowed:
            raise ValueError(f"custom field {field_id} is not in ZENDESK_MCP_ALLOWED_CUSTOM_FIELD_IDS")
        result.append({"id": int(field_id) if field_id.isdigit() else field_id, "value": item.get("value")})
    return result


def _metadata_diff(current: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    diff: dict[str, Any] = {}
    for key in ("priority", "type", "assignee_id", "group_id"):
        if key in args and args.get(key) is not None:
            diff[key] = {"before": current.get(key), "after": args.get(key)}
    updated_tags = _updated_tags(current, args)
    if updated_tags is not None:
        diff["tags"] = {"before": sorted(set(current.get("tags") or [])), "after": updated_tags}
    if args.get("custom_fields"):
        diff["custom_fields"] = {"before": "not expanded", "after": args.get("custom_fields")}
    return diff


def _updated_tags(current: dict[str, Any], args: dict[str, Any]) -> Optional[list[str]]:
    add_tags = _clean_str_list(args.get("add_tags"))
    remove_tags = _clean_str_list(args.get("remove_tags"))
    if not add_tags and not remove_tags:
        return None
    current_tags = set(current.get("tags") or [])
    return sorted((current_tags | set(add_tags)) - set(remove_tags))


def _cached_read(
    name: str,
    args: dict[str, Any],
    settings: Settings,
    loader: Callable[[], dict[str, Any]],
    *,
    force_refresh: bool = False,
    resource_id: int | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    ttl = settings.cache_ttl_seconds
    max_entries = settings.cache_max_entries
    if ttl <= 0 or max_entries <= 0:
        return loader()

    group = (settings, name, resource_id)
    key = (group, json.dumps(args, ensure_ascii=False, sort_keys=True))
    lock_key = (group, "") if resource_id is not None else key
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if not force_refresh and cached and cached[1] == version and cached[0] > time.monotonic():
            return copy.deepcopy(cached[2])
        load_lock = _CACHE_LOAD_LOCKS.setdefault(lock_key, threading.Lock())

    remaining = remaining_time()
    if not load_lock.acquire(timeout=remaining if remaining is not None else -1):
        raise Timeout("Zendesk cache load deadline exceeded")
    try:
        with _CACHE_LOCK:
            if force_refresh:
                for old_key in list(_CACHE):
                    if old_key[0] == group:
                        del _CACHE[old_key]
            cached = _CACHE.get(key)
            if cached and cached[1] == version and cached[0] > time.monotonic():
                return copy.deepcopy(cached[2])

        try:
            data = loader()
        except ZendeskApiError as e:
            if cached and cached[1] == version:
                stale = copy.deepcopy(cached[2])
                stale["_cache"] = {"stale": True, "error": e.message, "detail": e.detail}
                return stale
            raise

        remaining_time()
        # A standalone refresh cannot establish which ticket version the data belongs to.
        if not force_refresh or version is not None:
            with _CACHE_LOCK:
                now = time.monotonic()
                _prune_cache_locked(now, max_entries)
                _CACHE[key] = (now + ttl, version, copy.deepcopy(data))
        return data
    finally:
        load_lock.release()


def _prune_cache_locked(now: float, max_entries: int) -> None:
    for key, (expires_at, _, _) in list(_CACHE.items()):
        if expires_at <= now:
            _CACHE.pop(key, None)
    while len(_CACHE) >= max_entries:
        oldest_key = min(_CACHE, key=lambda key: _CACHE[key][0])
        _CACHE.pop(oldest_key, None)


def _compact_ticket(ticket: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    result = ticket.copy()
    if isinstance(result.get("custom_fields"), list):
        result.pop("fields", None)
    for key in ("custom_fields", "fields"):
        if isinstance(result.get(key), list):
            result[key] = [field for field in result[key] if not isinstance(field, dict) or field.get("value") is not None]
    if preview and isinstance(result.get("description"), str):
        result["description"] = _text_preview(result["description"])
    return result


def _compact_ticket_list(data: dict[str, Any]) -> dict[str, Any]:
    result = data.copy()
    for key in ("tickets", "results"):
        if isinstance(data.get(key), list):
            result[key] = [_compact_ticket(ticket, preview=True) for ticket in data[key]]
    return result


def _compact_comment(comment: dict[str, Any]) -> dict[str, Any]:
    result = comment.copy()
    result.pop("html_body", None)
    if result.get("plain_body"):
        result.pop("body", None)
    metadata = result.get("metadata")
    if isinstance(metadata, dict) and "system" in metadata:
        result["metadata"] = {key: value for key, value in metadata.items() if key != "system"}
    if isinstance(result.get("attachments"), list):
        keys = ("id", "file_name", "filename", "name", "url", "content_url", "content_type", "mime_type", "size", "inline", "deleted")
        result["attachments"] = [
            {key: attachment[key] for key in keys if key in attachment}
            for attachment in result["attachments"] if isinstance(attachment, dict)
        ]
    return result


def _compact_comments_page(data: dict[str, Any]) -> dict[str, Any]:
    if isinstance(data.get("comments"), list):
        return {**data, "comments": [_compact_comment(comment) for comment in data["comments"]]}
    return data.copy()


def _compact_conversation(data: dict[str, Any]) -> dict[str, Any]:
    result = data.copy()
    if isinstance(data.get("events"), list):
        events = []
        for event in data["events"]:
            compact = _compact_comment(event)
            if isinstance(compact.get("content"), dict):
                compact["content"] = _compact_comment(compact["content"])
            events.append(compact)
        result["events"] = events
    if isinstance(data.get("conversation_log"), dict):
        result["conversation_log"] = _compact_conversation(data["conversation_log"])
    return result


def _conversation_events(data: dict[str, Any]) -> list[dict[str, Any]]:
    return data.get("events") or (data.get("conversation_log") or {}).get("events") or []


def _comments_has_more(data: dict[str, Any], *, page: int, per_page: int) -> bool:
    meta = data.get("meta") or {}
    if "has_more" in meta:
        return bool(meta["has_more"])
    if "next_page" in data:
        return bool(data["next_page"])
    if isinstance(data.get("count"), int):
        return data["count"] > page * per_page
    return len(data.get("comments") or []) >= per_page


def _ticket_context(ticket: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    context = {}
    for role, collection, fields in (
        ("requester", "users", ("id", "name", "email", "role")),
        ("assignee", "users", ("id", "name", "email", "role")),
        ("organization", "organizations", ("id", "name", "domain_names")),
        ("group", "groups", ("id", "name")),
    ):
        user_id = ticket.get(f"{role}_id")
        if user_id is not None:
            related = next((row for row in data.get(collection) or [] if row.get("id") == user_id), None)
            if related is not None:
                context[role] = {field: related[field] for field in fields if field in related}
    return context


def _stale_snapshot(args: dict[str, Any], current: dict[str, Any]) -> Optional[dict[str, Any]]:
    expected_updated_at = args.get("expected_updated_at")
    if expected_updated_at and expected_updated_at != current.get("updated_at"):
        return _failure(
            "STALE_TICKET_SNAPSHOT",
            "ticket updated_at changed; refresh the ticket before updating status or metadata",
            expected_updated_at=expected_updated_at,
            actual_updated_at=current.get("updated_at"),
        )
    return None


def _attachments_from_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for comment in comments:
        for attachment in comment.get("attachments") or []:
            rows.append(
                {
                    "source": "comment",
                    "comment_id": comment.get("id"),
                    "author_id": comment.get("author_id"),
                    "created_at": comment.get("created_at"),
                    "id": attachment.get("id"),
                    "file_name": attachment.get("file_name") or attachment.get("filename"),
                    "content_url": attachment.get("content_url"),
                    "content_type": attachment.get("content_type"),
                    "size": attachment.get("size"),
                }
            )
    return rows


def _attachments_from_conversation_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for event in events:
        author = event.get("author") or {}
        for attachment in event.get("attachments") or []:
            rows.append(
                {
                    "source": "conversation_log",
                    "event_id": event.get("id"),
                    "author_id": author.get("id") or author.get("zen:support:user_id"),
                    "created_at": event.get("created_at") or event.get("timestamp"),
                    "id": attachment.get("id"),
                    "file_name": attachment.get("file_name") or attachment.get("filename") or attachment.get("name"),
                    "content_url": attachment.get("content_url") or attachment.get("url"),
                    "content_type": attachment.get("content_type") or attachment.get("mime_type"),
                    "size": attachment.get("size"),
                }
            )
        content = event.get("content") or {}
        media_url = content.get("media_url") if isinstance(content, dict) else None
        if media_url:
            rows.append(
                {
                    "source": "conversation_log",
                    "event_id": event.get("id"),
                    "author_id": author.get("id") or author.get("zen:support:user_id"),
                    "created_at": event.get("created_at") or event.get("timestamp"),
                    "id": content.get("attachment_id"),
                    "file_name": content.get("alt_text") or _file_name_from_url(str(media_url)),
                    "content_url": media_url,
                    "content_type": content.get("media_type"),
                    "size": content.get("media_size"),
                }
            )
    return rows


def _dedupe_attachments(attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for attachment in attachments:
        content_url = str(attachment.get("content_url") or "").strip()
        key = content_url or str(attachment.get("id") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(attachment)
    return result


def _file_name_from_url(content_url: str) -> str:
    parsed = urlparse(content_url)
    query_name = ""
    for part in (parsed.query or "").split("&"):
        key, sep, value = part.partition("=")
        if sep and key == "name" and value:
            query_name = unquote(value)
            break
    if query_name:
        return query_name.rsplit("/", 1)[-1] or "attachment"
    path_name = unquote((parsed.path or "").rstrip("/").rsplit("/", 1)[-1])
    return path_name or "attachment"


def _contains_forbidden_comment_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key) in FORBIDDEN_COMMENT_KEYS:
                return True
            if _contains_forbidden_comment_key(nested):
                return True
    if isinstance(value, list):
        return any(_contains_forbidden_comment_key(item) for item in value)
    return False


def _contains_forbidden_internal_note_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key) in FORBIDDEN_INTERNAL_NOTE_KEYS:
                return True
            if _contains_forbidden_internal_note_key(nested):
                return True
    if isinstance(value, list):
        return any(_contains_forbidden_internal_note_key(item) for item in value)
    return False


def _text_preview(text: str) -> str:
    if len(text) <= 500:
        return text
    return f"{text[:497]}..."


def _write_audit(settings: Settings, record: dict[str, Any]) -> str | None:
    audit_id = str(uuid4())
    path = Path(settings.audit_log)
    line = {
        "audit_id": audit_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **record,
    }
    try:
        encoded = json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n"
        with _AUDIT_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                f.write(encoded)
    except (OSError, TypeError, ValueError):
        logger.warning("Could not write Zendesk audit record %s", audit_id)
        return None
    return audit_id


def _ticket_snapshot(ticket: dict[str, Any]) -> dict[str, Any]:
    keys = [
        "id",
        "status",
        "priority",
        "type",
        "assignee_id",
        "group_id",
        "tags",
        "updated_at",
    ]
    return {key: ticket.get(key) for key in keys if key in ticket}


def _success(**payload: Any) -> dict[str, Any]:
    return {"success": True, **payload}


def _failure(code: str, error: str, **payload: Any) -> dict[str, Any]:
    return {"success": False, "code": code, "error": error, **payload}


def _required_int(args: dict[str, Any], name: str) -> int:
    value = args.get(name)
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be an integer")
    if parsed < 1:
        raise ValueError(f"{name} must be positive")
    return parsed


def _optional_int(args: dict[str, Any], name: str) -> Optional[int]:
    if args.get(name) is None:
        return None
    return _required_int(args, name)


def _required_str(args: dict[str, Any], name: str) -> str:
    value = str(args.get(name) or "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _optional_str(args: dict[str, Any], name: str) -> Optional[str]:
    if args.get(name) is None:
        return None
    value = str(args.get(name) or "").strip()
    return value or None


def _clean_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("tag fields must be arrays")
    seen: set[str] = set()
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _page(args: dict[str, Any]) -> int:
    return _bounded_int(args.get("page", 1), "page", minimum=1, maximum=10_000)


def _per_page(args: dict[str, Any], *, default: int = 25) -> int:
    return _bounded_int(args.get("per_page", default), "per_page", minimum=1, maximum=100)


def _bounded_int(value: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be an integer")
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return parsed

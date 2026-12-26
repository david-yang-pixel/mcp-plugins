from __future__ import annotations

from typing import Any


STATUS_VALUES = ["new", "open", "pending", "hold", "solved"]
PRIORITY_VALUES = ["low", "normal", "high", "urgent"]
TYPE_VALUES = ["question", "incident", "problem", "task"]

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 15 * 1024 * 1024
DEFAULT_MAX_TEXT_CHARS = 50_000
MAX_TEXT_CHARS = 500_000

# Single source of truth for annotations on tools that never change Zendesk or server state.
READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_ticket",
        "list_tickets",
        "search_tickets",
        "get_ticket_comments",
        "get_ticket_conversation_log",
        "list_attachments",
        "download_attachment",
        "get_user",
        "get_organization",
        "list_views",
        "get_view_tickets",
        "list_groups",
        "search_help_center",
        "get_article",
        "zendesk_auth_status",
    }
)

READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
WRITE_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


def _base_paging_properties() -> dict[str, Any]:
    return {
        "page": {"type": "integer", "minimum": 1, "default": 1},
        "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
    }


_REFRESH = {
    "type": "boolean", "default": False,
    "description": "Bypass the ticket cache for live data. Ticket details and comments can be up to 10 seconds old.",
}
_COMPACT = {"type": "boolean", "default": True, "description": "Set false for full Zendesk fields."}
_MAX_TEXT_CHARS = {"type": "integer", "minimum": 1, "maximum": MAX_TEXT_CHARS, "default": DEFAULT_MAX_TEXT_CHARS}


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "get_ticket",
        "description": (
            "Get a Zendesk ticket by ID. Read-only. Tool-level default is lightweight; "
            "for SaaS support tickets, include conversation log because Messaging is the source of truth."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "compact": _COMPACT,
                "include_context": {"type": "boolean", "default": False},
                "include_comments": {"type": "boolean", "default": False},
                "include_conversation_log": {"type": "boolean", "default": False},
                "include_attachment_files": {
                    "type": "boolean",
                    "default": False,
                    "description": "Download attachment text and emit binary attachments as MCP content blocks.",
                },
                "max_attachment_files": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "max_total_attachment_bytes": {
                    "type": "integer", "minimum": 1,
                    "maximum": MAX_TOTAL_ATTACHMENT_BYTES, "default": MAX_TOTAL_ATTACHMENT_BYTES,
                },
                "max_text_chars": _MAX_TEXT_CHARS,
                "conversation_page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "conversation_after": {"type": "string"},
                "force_refresh": _REFRESH,
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "list_tickets",
        "description": "List Zendesk tickets, optionally by status or assignee. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": _COMPACT,
                "status": {"type": "string", "enum": STATUS_VALUES},
                "assignee_id": {"type": "integer", "minimum": 1},
                "sort_by": {"type": "string", "default": "updated_at"},
                "sort_order": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
                **_base_paging_properties(),
            },
        },
    },
    {
        "name": "search_tickets",
        "description": "Search Zendesk tickets using Zendesk search syntax. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": _COMPACT,
                "query": {"type": "string", "minLength": 1},
                "sort_by": {"type": "string", "default": "updated_at"},
                "sort_order": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
                **_base_paging_properties(),
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_ticket_comments",
        "description": (
            "Get ticket comments. Read-only. Tool-level default is comments only; "
            "for SaaS support tickets, include Zendesk messaging conversation log."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "compact": _COMPACT,
                "include_conversation_log": {"type": "boolean", "default": False},
                "conversation_page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "conversation_after": {"type": "string"},
                "force_refresh": _REFRESH,
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "get_ticket_conversation_log",
        "description": (
            "Explicit cached read for Zendesk messaging conversation log. "
            "This is the source-of-truth customer thread for SaaS Messaging tickets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "compact": _COMPACT,
                "conversation_page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "conversation_after": {"type": "string"},
                "ticket_updated_at": {"type": "string"},
                "force_refresh": _REFRESH,
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "list_attachments",
        "description": (
            "Extract attachment metadata from ticket comments and Messaging conversation log by default. Read-only. "
            "Pass include_conversation_log=false only for a comments-only fast path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "include_conversation_log": {"type": "boolean", "default": True},
                "conversation_page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "conversation_after": {"type": "string"},
                "force_refresh": _REFRESH,
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "download_attachment",
        "description": (
            "Download a Zendesk attachment content_url. Text files return UTF-8 text. Binary files "
            "return an image, audio, or embedded resource block. Set include_base64_in_json for legacy binary JSON. "
            "Only same-subdomain Zendesk attachment URLs are allowed. Read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content_url": {"type": "string", "minLength": 1},
                "file_name": {"type": "string"},
                "include_base64_in_json": {"type": "boolean", "default": False},
                "max_text_chars": _MAX_TEXT_CHARS,
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_ATTACHMENT_BYTES,
                    "default": 10485760,
                },
            },
            "required": ["content_url"],
        },
    },
    {
        "name": "get_user",
        "description": "Get a Zendesk user by ID. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"user_id": {"type": "integer", "minimum": 1}},
            "required": ["user_id"],
        },
    },
    {
        "name": "get_organization",
        "description": "Get a Zendesk organization by ID. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"organization_id": {"type": "integer", "minimum": 1}},
            "required": ["organization_id"],
        },
    },
    {
        "name": "list_views",
        "description": "List Zendesk views. Read-only.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_view_tickets",
        "description": "List tickets in a Zendesk view. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": _COMPACT,
                "view_id": {"type": "integer", "minimum": 1},
                **_base_paging_properties(),
            },
            "required": ["view_id"],
        },
    },
    {
        "name": "list_groups",
        "description": "List Zendesk groups. Read-only.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "search_help_center",
        "description": "Search Zendesk Help Center articles. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "locale": {"type": "string", "default": "zh-cn"},
                **_base_paging_properties(),
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_article",
        "description": "Get a Zendesk Help Center article. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "article_id": {"type": "integer", "minimum": 1},
                "locale": {"type": "string", "default": "zh-cn"},
            },
            "required": ["article_id"],
        },
    },
    {
        "name": "add_internal_note",
        "description": (
            "Add a private internal note to a Zendesk ticket. Never creates public comments. "
            "Only call when the user explicitly asks to add an internal note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "body": {"type": "string", "minLength": 1},
                "explicit_user_internal_note_request": {"type": "string", "minLength": 1},
                "expected_updated_at": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "confirm": {"type": "boolean", "default": False},
                "actor": {"type": "string"},
            },
            "required": ["ticket_id", "body", "explicit_user_internal_note_request"],
        },
    },
    {
        "name": "update_ticket_status",
        "description": (
            "Update Zendesk ticket status without adding any comment. "
            "Only call when the user explicitly asks to change ticket status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "status": {"type": "string", "enum": STATUS_VALUES},
                "explicit_user_status_request": {"type": "string", "minLength": 1},
                "expected_updated_at": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "confirm": {"type": "boolean", "default": False},
                "confirm_solve": {"type": "boolean", "default": False},
                "actor": {"type": "string"},
            },
            "required": ["ticket_id", "status", "explicit_user_status_request"],
        },
    },
    {
        "name": "update_ticket_metadata",
        "description": (
            "Update non-comment Zendesk ticket metadata. Supports priority, type, assignee, "
            "group, incremental tag add/remove, and whitelisted custom fields. Does not support comments."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "priority": {"type": "string", "enum": PRIORITY_VALUES},
                "type": {"type": "string", "enum": TYPE_VALUES},
                "assignee_id": {"type": "integer", "minimum": 1},
                "group_id": {"type": "integer", "minimum": 1},
                "add_tags": {"type": "array", "items": {"type": "string"}},
                "remove_tags": {"type": "array", "items": {"type": "string"}},
                "custom_fields": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "value": {},
                        },
                        "required": ["id", "value"],
                    },
                },
                "explicit_user_metadata_request": {"type": "string", "minLength": 1},
                "expected_updated_at": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "confirm": {"type": "boolean", "default": False},
                "actor": {"type": "string"},
            },
            "required": ["ticket_id", "explicit_user_metadata_request"],
        },
    },
    {
        "name": "zendesk_auth_status",
        "description": "Show whether this MCP is authorized to Zendesk with OAuth and as which Zendesk user ID. No secrets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zendesk_auth_start",
        "description": (
            "Begin the one-time Zendesk OAuth login. Returns an authorization URL for the user to open in a browser. "
            "After allowing access the browser goes to http://127.0.0.1:8765/callback?code=... (the page may not load); "
            "the user copies that full address for zendesk_auth_complete. Only use when the user asks to log in or "
            "when Zendesk tools report that OAuth is not authorized."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zendesk_auth_complete",
        "description": (
            "Finish the Zendesk OAuth login with the full redirected address copied from the browser after "
            "zendesk_auth_start. Stores rotating tokens on the server; the first authorized user is pinned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "callback_url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Full address starting with http://127.0.0.1:8765/callback?code=",
                },
            },
            "required": ["callback_url"],
        },
    },
]


def tool_annotations(name: str) -> dict[str, bool]:
    return dict(READ_ONLY_ANNOTATIONS if name in READ_ONLY_TOOL_NAMES else WRITE_ANNOTATIONS)


for _tool in TOOL_SCHEMAS:
    _tool["annotations"] = tool_annotations(_tool["name"])
del _tool

TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in TOOL_SCHEMAS)

_TOOL_PREFIX = "zendesk_"


def resolve_disabled_tools(raw: str) -> frozenset[str]:
    """Parse a comma-separated tool list; names may be given with or without the ``zendesk_`` prefix."""
    resolved: set[str] = set()
    for item in raw.split(","):
        name = item.strip()
        if not name:
            continue
        candidates = [name, _TOOL_PREFIX + name]
        if name.startswith(_TOOL_PREFIX):
            candidates.append(name[len(_TOOL_PREFIX):])
        resolved.update(candidate for candidate in candidates if candidate in TOOL_NAMES)
    return frozenset(resolved)


def enabled_tool_schemas(disabled: frozenset[str]) -> list[dict[str, Any]]:
    return [tool for tool in TOOL_SCHEMAS if tool["name"] not in disabled]

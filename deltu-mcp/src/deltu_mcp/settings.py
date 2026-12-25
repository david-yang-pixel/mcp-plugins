"""Configuration for the HTTP OAuth server. Local stdio uses the user's CLI."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def split(value):
    return [x for x in re.split(r"[\s,]+", value) if x]


@dataclass
class Settings:
    issuer: str
    data_dir: Path
    api_key: str
    allowed_redirect_uris: list[str]
    allowed_emails: list[str]
    allowed_ids: list[str]
    static_client_id: str = ""
    static_client_secret: str = ""
    pending_ttl_seconds: int = 1200
    access_token_ttl_seconds: int = 3600
    code_ttl_seconds: int = 300
    max_clients: int = 1000

    @classmethod
    def from_env(cls):
        env = os.environ
        return cls(
            env.get("MCP_PUBLIC_URL", "").strip().rstrip("/"),
            Path(env.get("DELTU_MCP_DATA_DIR", "/var/lib/mcp/deltu")).resolve(),
            env.get("DELTU_MCP_API_KEY", ""),
            split(env.get("MCP_ALLOWED_REDIRECT_URIS", "")),
            split(env.get("MCP_ALLOWED_EMAILS", "").lower()),
            split(env.get("MCP_ALLOWED_USER_IDS", "")),
            env.get("MCP_STATIC_CLIENT_ID", ""),
            env.get("MCP_STATIC_CLIENT_SECRET", ""),
        )

    def __post_init__(self):
        if len(self.api_key.strip()) < 32 or not self.api_key.isascii() or not self.api_key.isprintable():
            raise ValueError("DELTU_MCP_API_KEY must be at least 32 printable ASCII characters")
        if not self.allowed_redirect_uris or not (self.allowed_emails or self.allowed_ids):
            raise ValueError("Configure allowed OAuth redirect URIs and Deltu emails or user IDs")
        if self.static_client_secret and not self.static_client_id:
            raise ValueError("MCP_STATIC_CLIENT_SECRET requires MCP_STATIC_CLIENT_ID")
        for url in [self.issuer, *self.allowed_redirect_uris]:
            u = urlsplit(url)
            local = u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")
            if (
                not u.hostname
                or u.username is not None
                or u.fragment
                or (u.scheme != "https" and not local)
                or "*" in url
                or "\\" in url
            ):
                raise ValueError("Use exact HTTPS URLs or loopback HTTP URLs")
        if urlsplit(self.issuer).query:
            raise ValueError("MCP_PUBLIC_URL must not contain a query")

    def allows(self, user_id, email):
        return bool(user_id and (user_id in self.allowed_ids or email.lower() in self.allowed_emails))

    @property
    def scopes(self):
        return ["deltu:read", "deltu:write"]

    @property
    def base_path(self):
        return urlsplit(self.issuer).path

    @property
    def resource(self):
        return self.issuer + "/mcp"

    @property
    def sessions_dir(self):
        return self.data_dir / "sessions"

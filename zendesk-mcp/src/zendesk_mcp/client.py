from __future__ import annotations

import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import SplitResult, unquote, urlsplit

import requests
from requests.exceptions import ConnectionError, RequestException, Timeout

from .oauth import DEFAULT_SCOPE, OAuthError, ZendeskBearerAuth, get_provider
from .settings import Settings, get_settings
from .transport import API_SESSION, ATTACHMENT_CDN_SESSION, is_public_address, remaining_time, request_timeout


class ZendeskApiError(Exception):
    def __init__(self, status_code: int, message: str, detail: str = "") -> None:
        self.status_code = status_code
        self.message = message
        self.detail = detail
        super().__init__(f"[{status_code}] {message}")


_RETRY_STATUSES = {429, 502, 503, 504}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_RETRY_DELAY = 10.0


class ZendeskClient:
    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = self.settings.zendesk_base_url
        self.session = API_SESSION
        self.cdn_session = ATTACHMENT_CDN_SESSION
        self.auth = (f"{self.settings.zendesk_email}/token", self.settings.zendesk_api_token)

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        self._ensure_configured()
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        response = self._send_authenticated(
            method, url, endpoint, params=params, json=json_data,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        try:
            _check_response(response, endpoint)
            if not response.content:
                return {}
            try:
                data = response.json()
            except ValueError:
                raise ZendeskApiError(502, "Invalid JSON from Zendesk", endpoint) from None
            if not isinstance(data, dict):
                raise ZendeskApiError(502, "Zendesk API response must be a JSON object", endpoint)
            return data
        finally:
            response.close()

    def _send_authenticated(
        self, method: str, url: str, endpoint: str, **kwargs: Any,
    ) -> requests.Response:
        if not self.settings.uses_oauth:
            return self._send(self.session, method, url, endpoint, auth=self.auth, **kwargs)

        provider = _oauth_provider(self.settings)
        try:
            token = provider.access_token()
            response = self._send(self.session, method, url, endpoint, auth=ZendeskBearerAuth(provider, token=token), **kwargs)
            if response.status_code != 401:
                return response
            response.close()
            token = provider.access_token(rejected=token)
        except OAuthError as exc:
            raise _oauth_api_error(exc) from None
        # An explicit authentication rejection is safe to resend once, including for writes.
        return self._send(self.session, method, url, endpoint, auth=ZendeskBearerAuth(provider, token=token), **kwargs)

    def _send(
        self,
        session: requests.Session,
        method: str,
        url: str,
        endpoint: str,
        *,
        stream: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        retries = self.settings.max_retries if method in {"GET", "HEAD"} else 0
        for attempt in range(retries + 1):
            response = None
            delay = min(_MAX_RETRY_DELAY, 0.25 * 2 ** min(attempt, 6))
            try:
                response = session.request(
                    method, url, stream=True, allow_redirects=False,
                    timeout=request_timeout(
                        self.settings.connect_timeout_seconds, self.settings.read_timeout_seconds,
                    ),
                    **kwargs,
                )
                remaining = remaining_time()
                if response.status_code in _RETRY_STATUSES and attempt < retries:
                    retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                    if retry_after is not None:
                        delay = retry_after
                    if remaining is None or delay < remaining:
                        response.close()
                        response = None
                if response is not None:
                    if not stream and response.status_code != 401:
                        _ = response.content
                    remaining_time()
                    return response
            except OAuthError as exc:
                raise _oauth_api_error(exc) from None
            except RequestException as exc:
                if response is not None:
                    response.close()
                if not isinstance(exc, (Timeout, ConnectionError)):
                    raise ZendeskApiError(502, "Invalid Zendesk HTTP response", endpoint) from None
                if attempt == retries:
                    message = "Zendesk request timed out" if isinstance(exc, Timeout) else "Zendesk connection failed"
                    raise ZendeskApiError(0, message, endpoint) from None
            remaining = remaining_time()
            if remaining is not None and delay >= remaining:
                raise ZendeskApiError(0, "Zendesk request timed out", endpoint)
            time.sleep(delay)
        raise ZendeskApiError(0, "Zendesk request failed", endpoint)

    def _ensure_configured(self) -> None:
        if not self.settings.zendesk_subdomain:
            raise ZendeskApiError(503, "ZENDESK_SUBDOMAIN is not configured")
        if self.settings.uses_oauth:
            if not self.settings.zendesk_oauth_file:
                raise ZendeskApiError(503, "ZENDESK_OAUTH_FILE is not configured")
            return
        if self.settings.zendesk_auth_mode != "api_token":
            raise ZendeskApiError(503, "ZENDESK_AUTH_MODE must be api_token or oauth")
        if not self.settings.zendesk_email:
            raise ZendeskApiError(503, "ZENDESK_EMAIL is not configured")
        if not self.settings.zendesk_api_token:
            raise ZendeskApiError(503, "ZENDESK_API_TOKEN is not configured")

    def _get(self, endpoint: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return self._request("GET", endpoint, params=params)

    def _put(self, endpoint: str, json_data: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", endpoint, json_data=json_data)

    def get_ticket(self, ticket_id: int, *, include_context: bool = False) -> dict[str, Any]:
        params = {"include": "users,organizations,groups"} if include_context else None
        return self._get(f"tickets/{ticket_id}", params=params)

    def list_tickets(
        self,
        *,
        status: Optional[str] = None,
        assignee_id: Optional[int] = None,
        page: int = 1,
        per_page: int = 25,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        if status:
            query = f"type:ticket status:{status}"
            if assignee_id is not None:
                query += f" assignee:{assignee_id}"
            data = self.search_tickets(
                query=query,
                page=page,
                per_page=per_page,
                sort_by=sort_by,
                sort_order=sort_order,
            )
            # Keep the search response's legacy results key for existing callers.
            return {**data, "tickets": data.get("results", [])}
        params = {
            "page": page,
            "per_page": per_page,
            "sort_by": sort_by,
            "sort_order": sort_order,
        }
        if assignee_id:
            return self._get(f"users/{assignee_id}/tickets/assigned", params=params)
        return self._get("tickets", params=params)

    def search_tickets(
        self,
        *,
        query: str,
        page: int = 1,
        per_page: int = 25,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        normalized = query if "type:" in query else f"type:ticket {query}"
        return self._get(
            "search",
            params={
                "query": normalized,
                "page": page,
                "per_page": per_page,
                "sort_by": sort_by,
                "sort_order": sort_order,
            },
        )

    def update_ticket(self, ticket_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        return self._put(f"tickets/{ticket_id}", {"ticket": fields})

    def add_internal_note(self, ticket_id: int, body: str) -> dict[str, Any]:
        return self.update_ticket(
            ticket_id,
            {
                "comment": {
                    "body": body,
                    "public": False,
                }
            },
        )

    def get_ticket_comments(self, ticket_id: int, *, page: int = 1, per_page: int = 100) -> dict[str, Any]:
        return self._get(
            f"tickets/{ticket_id}/comments",
            params={"page": page, "per_page": per_page},
        )

    def get_ticket_conversation_log(
        self,
        ticket_id: int,
        *,
        page_size: int = 100,
        after: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page[size]": page_size}
        if after:
            params["page[after]"] = after
        return self._get(f"tickets/{ticket_id}/conversation_log", params=params)

    def get_user(self, user_id: int) -> dict[str, Any]:
        return self._get(f"users/{user_id}")

    def get_organization(self, organization_id: int) -> dict[str, Any]:
        return self._get(f"organizations/{organization_id}")

    def list_views(self) -> dict[str, Any]:
        return self._get("views")

    def get_view_tickets(self, view_id: int, *, page: int = 1, per_page: int = 25) -> dict[str, Any]:
        return self._get(
            f"views/{view_id}/tickets",
            params={"page": page, "per_page": per_page},
        )

    def list_groups(self) -> dict[str, Any]:
        return self._get("groups")

    def search_help_center(
        self,
        *,
        query: str,
        locale: str = "zh-cn",
        page: int = 1,
        per_page: int = 25,
    ) -> dict[str, Any]:
        return self._get(
            "help_center/articles/search",
            params={
                "query": query,
                "locale": locale,
                "page": page,
                "per_page": per_page,
            },
        )

    def get_article(self, article_id: int, *, locale: str = "zh-cn") -> dict[str, Any]:
        return self._get(f"help_center/{locale}/articles/{article_id}")

    def download_attachment(self, content_url: str, *, max_bytes: int) -> dict[str, Any]:
        self._ensure_configured()
        if not _is_allowed_attachment_url(content_url, self.settings):
            raise ZendeskApiError(400, "Expected a same-subdomain Zendesk attachment URL")
        sc_attachment_id = _sc_attachment_id(content_url)
        if sc_attachment_id:
            response = self._download_sc_attachment(sc_attachment_id)
        else:
            response = self._download_attachment_url(content_url)
        try:
            return _read_attachment_response(response, max_bytes)
        except RequestException as exc:
            message = "Zendesk attachment download timed out" if isinstance(exc, Timeout) else "Zendesk attachment stream failed"
            raise ZendeskApiError(0, message) from None
        finally:
            response.close()

    def _download_attachment_url(self, content_url: str) -> requests.Response:
        headers = {"Accept": "*/*", "Accept-Encoding": "identity"}
        response = self._send_authenticated("GET", content_url, "attachment", headers=headers, stream=True)
        for _ in range(5):
            if response.status_code not in _REDIRECT_STATUSES:
                return response
            redirect_url = response.headers.get("Location", "")
            response.close()
            if not _is_safe_attachment_redirect(redirect_url):
                raise ZendeskApiError(502, "Zendesk attachment redirect must target a public HTTPS URL")
            response = self._send(
                self.cdn_session, "GET", redirect_url, "attachment CDN",
                headers=headers, stream=True,
            )
        if response.status_code not in _REDIRECT_STATUSES:
            return response
        response.close()
        raise ZendeskApiError(502, "Zendesk attachment has too many redirects")

    def _download_sc_attachment(self, attachment_id: str) -> requests.Response:
        return self._download_attachment_url(f"{self.base_url}/ticket_attachments/{attachment_id}/content")


def _check_response(response: requests.Response, endpoint: str, *, attachment: bool = False) -> None:
    status = response.status_code
    if status == 401:
        raise ZendeskApiError(401, "Zendesk authentication failed")
    if status == 403:
        raise ZendeskApiError(403, "Zendesk permission denied")
    if status == 404:
        raise ZendeskApiError(404, "Zendesk resource not found", endpoint)
    if status == 429:
        retry_after = response.headers.get("Retry-After", "60")
        raise ZendeskApiError(429, "Zendesk rate limit exceeded", f"retry_after={retry_after}")
    if status == 422 and not attachment:
        raise ZendeskApiError(422, "Zendesk validation failed", _response_detail(response))
    if not 200 <= status < 300:
        if attachment:
            raise ZendeskApiError(status, "Zendesk attachment download failed", endpoint)
        raise ZendeskApiError(status, "Zendesk API request failed", _response_detail(response))


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = int(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return min(_MAX_RETRY_DELAY, max(0.0, seconds))


def _read_attachment_response(response: requests.Response, max_bytes: int) -> dict[str, Any]:
    _check_response(response, "attachment", attachment=True)
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise ZendeskApiError(413, "Zendesk attachment too large", f"max_bytes={max_bytes}")
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=min(max_bytes + 1, 64 * 1024)):
        remaining_time()
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ZendeskApiError(413, "Zendesk attachment too large", f"max_bytes={max_bytes}")
        chunks.append(chunk)

    remaining_time()
    return {
        "content": b"".join(chunks),
        "content_type": (response.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip(),
        "size": total,
    }


def _https_url(url: str) -> SplitResult | None:
    if not url or "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https" and parsed.hostname and parsed.port in (None, 443)
            and parsed.username is None and parsed.password is None and not parsed.fragment
        ):
            return parsed
    except ValueError:
        pass
    return None


def _is_allowed_attachment_url(content_url: str, settings: Settings) -> bool:
    parsed = _https_url(content_url)
    if parsed is None or parsed.hostname != f"{settings.zendesk_subdomain.lower()}.zendesk.com":
        return False
    parts = parsed.path.removesuffix("/").split("/")[1:]
    for part in parts:
        decoded = unquote(part)
        if (
            not decoded or decoded in {".", ".."} or unquote(decoded) != decoded
            or "/" in decoded or "\\" in decoded
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
        ):
            return False
    if parts[:3] == ["sc", "attachments", "v2"]:
        return _sc_attachment_id(content_url) is not None
    if parts[:2] == ["api", "v2"]:
        parts = parts[2:]
    return len(parts) >= 2 and parts[0] in {"attachments", "ticket_attachments"}


def _sc_attachment_id(content_url: str) -> Optional[str]:
    parts = urlsplit(content_url).path.split("/")[1:]
    if len(parts) >= 4 and parts[:3] == ["sc", "attachments", "v2"]:
        attachment_id = parts[3]
        if attachment_id.isascii() and attachment_id.replace("-", "").replace("_", "").isalnum():
            return attachment_id
    return None


def _is_safe_attachment_redirect(url: str) -> bool:
    parsed = _https_url(url)
    if parsed is None:
        return False
    host = parsed.hostname.rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local")):
        return False
    try:
        return is_public_address(host)
    except ValueError:
        # The CDN adapter validates all resolved addresses at connection time.
        return True


def _oauth_provider(settings: Settings):
    return get_provider(
        subdomain=settings.zendesk_subdomain,
        path=settings.zendesk_oauth_file,
        client_id=settings.zendesk_oauth_client_id,
        scope=settings.zendesk_oauth_scope or DEFAULT_SCOPE,
        expected_user_id=settings.zendesk_oauth_expected_user_id,
        timeout=(settings.connect_timeout_seconds, settings.read_timeout_seconds),
    )


def _oauth_api_error(exc: OAuthError) -> ZendeskApiError:
    return ZendeskApiError(401 if exc.reauthorize else 503, str(exc))


def _response_detail(response: requests.Response) -> str:
    try:
        data = response.json()
    except Exception:
        return response.text[:500]
    if isinstance(data, dict):
        detail = data.get("error") or data.get("description") or data.get("details")
        return str(detail)[:500]
    return str(data)[:500]

from __future__ import annotations

import socket
from io import BytesIO
from unittest.mock import Mock

import pytest
import requests
from requests.exceptions import ConnectionError, ReadTimeout, Timeout
from urllib3.exceptions import NewConnectionError

from zendesk_mcp.client import ZendeskApiError, ZendeskClient, _is_allowed_attachment_url
from zendesk_mcp.settings import Settings
from zendesk_mcp.transport import _PublicHTTPSConnection, request_deadline


def _settings(max_retries: int) -> Settings:
    return Settings(
        api_key="z" * 32,
        host="127.0.0.1",
        port=8100,
        workers=1,
        audit_log="./audit.jsonl",
        allowed_custom_field_ids="",
        request_timeout_seconds=30.0,
        connect_timeout_seconds=3.0,
        read_timeout_seconds=20.0,
        max_retries=max_retries,
        cache_ttl_seconds=300.0,
        cache_max_entries=256,
        download_max_bytes=10 * 1024 * 1024,
        zendesk_subdomain="example",
        zendesk_email="agent@example.com",
        zendesk_api_token="token",
    )


def _response(status=200, content=b"", **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.raw = BytesIO(content)
    return response


@pytest.mark.parametrize("failure", [Timeout(), ConnectionError(), 502, 503, 504])
def test_read_retries_transient_errors(monkeypatch, failure):
    client = ZendeskClient(_settings(max_retries=1))
    first = _response(failure) if isinstance(failure, int) else failure
    client.session = Mock()
    client.session.request.side_effect = [first, _response(content=b'{"views":[]}')]
    sleep = Mock()
    monkeypatch.setattr("zendesk_mcp.client.time.sleep", sleep)

    assert client._get("views") == {"views": []}
    assert client.session.request.call_count == 2
    assert client.session.request.call_args.kwargs["timeout"] == (3.0, 20.0)
    sleep.assert_called_once_with(0.25)
    if isinstance(first, requests.Response):
        assert first.raw.closed


@pytest.mark.parametrize("retry_after,delay", [("100", 10), ("2", 2), ("invalid", 0.25)])
def test_rate_limit_respects_bounded_retry_after(monkeypatch, retry_after, delay):
    client = ZendeskClient(_settings(max_retries=2))
    client.session = Mock()
    client.session.request.side_effect = [_response(429, **{"Retry-After": retry_after}), _response()]
    sleep = Mock()
    monkeypatch.setattr("zendesk_mcp.client.time.sleep", sleep)
    assert client._request("HEAD", "views") == {}
    sleep.assert_called_once_with(delay)


def test_rate_limit_does_not_retry_past_deadline(monkeypatch):
    client = ZendeskClient(_settings(max_retries=2))
    client.session = Mock()
    client.session.request.return_value = _response(429, **{"Retry-After": "10"})
    sleep = Mock()
    monkeypatch.setattr("zendesk_mcp.client.time.sleep", sleep)
    with request_deadline(1), pytest.raises(ZendeskApiError) as raised:
        client._get("views")
    assert raised.value.status_code == 429
    assert client.session.request.call_count == 1
    assert client.session.request.call_args.kwargs["timeout"].total <= 1
    sleep.assert_not_called()


@pytest.mark.parametrize("failure,status", [(ReadTimeout(), 0), (ConnectionError(), 0), (429, 429), (503, 503)])
def test_put_never_retries_transport_or_transient_http_errors(failure, status):
    client = ZendeskClient(_settings(max_retries=3))
    client.session = Mock()
    if isinstance(failure, int):
        client.session.request.return_value = _response(failure)
    else:
        client.session.request.side_effect = failure
    with pytest.raises(ZendeskApiError) as raised:
        client.add_internal_note(123, "Investigated from logs.")
    assert raised.value.status_code == status
    assert client.session.request.call_count == 1


def test_client_adds_internal_note_as_private_comment():
    client = ZendeskClient(_settings(max_retries=0))
    client.session = Mock()
    client.session.request.return_value = _response(content=b'{"ticket":{"id":123,"updated_at":"u2"}}')
    assert client.add_internal_note(123, "Investigated from logs.") == {"ticket": {"id": 123, "updated_at": "u2"}}
    args, kwargs = client.session.request.call_args
    assert args == ("PUT", "https://example.zendesk.com/api/v2/tickets/123")
    assert kwargs["json"] == {"ticket": {"comment": {"body": "Investigated from logs.", "public": False}}}
    assert kwargs["allow_redirects"] is False


def test_list_tickets_combines_status_and_assignee_and_preserves_legacy_results():
    client = ZendeskClient(_settings(max_retries=0))
    client.session = Mock()
    client.session.request.return_value = _response(content=b'{"results":[{"id":123}],"count":1,"next_page":null}')
    data = client.list_tickets(status="open", assignee_id=234, page=2, per_page=12)
    args, kwargs = client.session.request.call_args
    assert args == ("GET", "https://example.zendesk.com/api/v2/search")
    assert kwargs["params"] == {
        "query": "type:ticket status:open assignee:234", "page": 2, "per_page": 12,
        "sort_by": "updated_at", "sort_order": "desc",
    }
    assert data == {"results": [{"id": 123}], "tickets": [{"id": 123}], "count": 1, "next_page": None}


def test_ticket_sideload_and_organization_use_expected_endpoints():
    client = ZendeskClient(_settings(max_retries=0))
    client._get = Mock(side_effect=[{"ticket": {"id": 1}}, {"organization": {"id": 2}}])
    assert client.get_ticket(1, include_context=True) == {"ticket": {"id": 1}}
    client._get.assert_called_with("tickets/1", params={"include": "users,organizations,groups"})
    assert client.get_organization(2) == {"organization": {"id": 2}}
    client._get.assert_called_with("organizations/2")


@pytest.mark.parametrize("body", [b"<html>Maintenance</html>", b"[]", b"null"])
def test_invalid_api_json_maps_to_bad_gateway(body):
    client = ZendeskClient(_settings(max_retries=0))
    client.session = Mock()
    client.session.request.return_value = _response(content=body)
    with pytest.raises(ZendeskApiError) as raised:
        client.get_ticket(1)
    assert raised.value.status_code == 502


def test_process_sessions_reuse_pools_without_ambient_proxies_or_auth():
    first, second = (ZendeskClient(_settings(max_retries=0)) for _ in range(2))
    assert first.session is second.session
    assert first.cdn_session is second.cdn_session
    assert first.session is not first.cdn_session
    for session in (first.session, first.cdn_session):
        assert session.trust_env is False
        assert session.auth is None
        assert isinstance(session.get_adapter("https://example.com"), requests.adapters.HTTPAdapter)


def test_sc_attachment_resolves_via_unsigned_pooled_cdns_and_closes_responses():
    client = ZendeskClient(_settings(max_retries=0))
    client.session, client.cdn_session = Mock(), Mock()
    first = _response(302, Location="https://signed.example/download")
    second = _response(302, Location="https://cdn.example/download")
    final = _response(200, b"PNGDATA", **{"Content-Type": "image/png"})
    client.session.request.return_value = first
    client.cdn_session.request.side_effect = [second, final]

    downloaded = client.download_attachment("https://example.zendesk.com/sc/attachments/v2/01ABC/screenshot.png", max_bytes=1024)
    assert downloaded == {"content": b"PNGDATA", "content_type": "image/png", "size": 7}
    assert client.session.request.call_args.args == ("GET", "https://example.zendesk.com/api/v2/ticket_attachments/01ABC/content")
    assert client.session.request.call_args.kwargs["auth"] == client.auth
    assert [call.args[1] for call in client.cdn_session.request.call_args_list] == ["https://signed.example/download", "https://cdn.example/download"]
    for call in client.cdn_session.request.call_args_list:
        assert "auth" not in call.kwargs and call.kwargs["stream"] and not call.kwargs["allow_redirects"]
    assert first.raw.closed and second.raw.closed
    assert final._content_consumed


@pytest.mark.parametrize("location", ["", "http://cdn.example/file", "https://127.0.0.1/file", "https://224.0.0.1/file", "https://[::1]/file", "https://cdn.example:8443/file"])
def test_attachment_rejects_invalid_redirect_without_contacting_cdn(location):
    client = ZendeskClient(_settings(max_retries=0))
    client.session, client.cdn_session = Mock(), Mock()
    response = _response(302, Location=location)
    client.session.request.return_value = response
    with pytest.raises(ZendeskApiError, match="public HTTPS"):
        client.download_attachment("https://example.zendesk.com/attachments/token/example", max_bytes=1024)
    assert response.raw.closed
    client.cdn_session.request.assert_not_called()


def test_cdn_connection_pins_validated_ip_and_rejects_non_public_dns(monkeypatch):
    lookup = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))])
    connect = Mock()
    monkeypatch.setattr("zendesk_mcp.transport.socket.getaddrinfo", lookup)
    monkeypatch.setattr("zendesk_mcp.transport.create_connection", connect)
    connection = _PublicHTTPSConnection("cdn.example", port=443, timeout=1)
    assert connection._new_conn() is connect.return_value
    assert connect.call_args.args[0] == ("8.8.8.8", 443)
    assert connection.host == "cdn.example"

    lookup.return_value.append((socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.0.1", 443)))
    connect.reset_mock()
    with pytest.raises(NewConnectionError, match="public addresses"):
        connection._new_conn()
    connect.assert_not_called()


@pytest.mark.parametrize("path", ["/attachments/token/file", "/api/v2/ticket_attachments/42/content", "/sc/attachments/v2/01ABC/file.png", "/attachments/abc/name%20with%20spaces.log"])
def test_allowed_zendesk_attachment_paths(path):
    assert _is_allowed_attachment_url("https://example.zendesk.com:443" + path, _settings(max_retries=0))


@pytest.mark.parametrize("url", [
    "https://example.zendesk.com:444/attachments/abc",
    "https://user@example.zendesk.com/attachments/abc",
    "https://example.zendesk.com/other/attachments/abc",
    "https://example.zendesk.com/attachments/../tickets/1",
    "https://example.zendesk.com/attachments/%252e%252e/tickets/1",
    "https://example.zendesk.com/attachments/%2fabc",
    "https://example.zendesk.com/sc/attachments/v2/a%3Fq/file.png",
])
def test_rejects_noncanonical_attachment_urls(url):
    assert not _is_allowed_attachment_url(url, _settings(max_retries=0))


@pytest.mark.parametrize("reported_length", [None, "100"])
def test_download_closes_attachment_connection_on_size_error(reported_length):
    client = ZendeskClient(_settings(max_retries=0))
    client.session = Mock()
    response = _response(content=b"big attachment")
    if reported_length:
        response.headers["Content-Length"] = reported_length
    client.session.request.return_value = response
    with pytest.raises(ZendeskApiError) as raised:
        client.download_attachment("https://example.zendesk.com/attachments/token/example", max_bytes=4)
    assert raised.value.status_code == 413
    assert response.raw.closed

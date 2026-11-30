from __future__ import annotations

import ipaddress
import socket
import time
from contextlib import contextmanager
from contextvars import ContextVar
from http.cookiejar import DefaultCookiePolicy

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util import Timeout
from urllib3.util.connection import create_connection


_DEADLINE: ContextVar[float | None] = ContextVar("zendesk_request_deadline", default=None)
_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")


@contextmanager
def request_deadline(seconds: float):
    token = _DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining_time() -> float | None:
    deadline = _DEADLINE.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise requests.Timeout("Zendesk tool deadline exceeded")
    return remaining


def request_timeout(connect: float, read: float) -> Timeout | tuple[float, float]:
    remaining = remaining_time()
    if remaining is None:
        return connect, read
    return Timeout(total=remaining, connect=min(connect, remaining), read=min(read, remaining))


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.is_site_local or ip.sixtofour or ip.teredo or ip in _NAT64_NETWORK:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _PublicHTTPSConnection(HTTPSConnection):
    """Check the DNS results used to connect while retaining TLS hostname verification."""

    def _new_conn(self) -> socket.socket:
        try:
            records = socket.getaddrinfo(self.host.strip("[]"), self.port, type=socket.SOCK_STREAM)
            addresses = list(dict.fromkeys(record[4][0] for record in records))
            if not addresses or not all(is_public_address(address) for address in addresses):
                raise OSError("Attachment host must resolve to public addresses")

            last_error = None
            for address in addresses:
                remaining = remaining_time()
                timeout = self.timeout if remaining is None else min(self.timeout, remaining)
                try:
                    return create_connection(
                        (address, self.port), timeout,
                        source_address=self.source_address, socket_options=self.socket_options,
                    )
                except OSError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
        except (socket.timeout, requests.Timeout) as exc:
            raise ConnectTimeoutError(self, "Attachment connection timed out") from exc
        except OSError as exc:
            raise NewConnectionError(self, f"Attachment connection failed: {exc}") from exc
        raise NewConnectionError(self, "Attachment host has no addresses")


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicHTTPAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": _PublicHTTPSPool}


class _PoolSession(requests.Session):
    def get_redirect_target(self, response: requests.Response) -> None:
        # The caller validates each redirect before another request is sent.
        return None


def _session(adapter: HTTPAdapter) -> requests.Session:
    session = _PoolSession()
    session.trust_env = False
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=()))
    session.mount("https://", adapter)
    return session


# Each process shares connection pools. Authentication and headers belong to each request.
API_SESSION = _session(HTTPAdapter(pool_maxsize=16))
ATTACHMENT_CDN_SESSION = _session(_PublicHTTPAdapter(pool_connections=16, pool_maxsize=8))

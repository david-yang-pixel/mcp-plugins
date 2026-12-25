"""MCP OAuth HTTP endpoints using the same client and discovery contract as difyctl-mcp."""

import asyncio
import base64
import binascii
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.transport_security import (
    RequestBodyLimitMiddleware,
    TransportSecuritySettings,
)
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from .login import Login
from .oauth import HashedClientAuthenticator, Provider, authorize_cookie
from .settings import Settings
from .store import Store

MCP_BODY_LIMIT = 128 * 1024
FORM_BODY_LIMIT = 64 * 1024
RATE_LIMITS = {
    "/register": (20, 3600),
    "/token": (60, 60),
    "/revoke": (60, 60),
    "/authorize": (30, 60),
    "/login": (240, 60),
}


class RateLimit:
    """Per-client-IP sliding windows for the OAuth and login endpoints."""

    def __init__(self, app: ASGIApp):
        self.app = app
        self.state = app.state
        self.hits: dict[tuple[str, str], deque] = defaultdict(deque)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            rule = next((key for key in RATE_LIMITS if path == key or path.startswith(key + "/")), None)
            if rule:
                headers = dict(scope.get("headers") or [])
                # The port is published on 127.0.0.1 only, so X-Real-IP comes from the local Nginx.
                ip = headers.get(b"x-real-ip", b"").decode() or (scope.get("client") or ("unknown",))[0]
                limit, window = RATE_LIMITS[rule]
                now = time.monotonic()
                bucket = self.hits[(rule, ip)]
                while bucket and bucket[0] <= now - window:
                    bucket.popleft()
                if len(bucket) >= limit:
                    retry = int(bucket[0] + window - now) + 1
                    await JSONResponse(
                        {"error": "rate_limited", "error_description": "Too many requests"},
                        status_code=429,
                        headers={"Retry-After": str(retry)},
                    )(scope, receive, send)
                    return
                bucket.append(now)
                if len(self.hits) > 50_000:
                    self.hits.clear()
        await self.app(scope, receive, send)


def cors(app: ASGIApp, methods: list[str]) -> ASGIApp:
    return CORSMiddleware(
        app=app, allow_origins="*", allow_methods=methods, allow_headers=["mcp-protocol-version"]
    )


def limited(endpoint) -> ASGIApp:
    return RequestBodyLimitMiddleware(request_response(endpoint), FORM_BODY_LIMIT)


def basic_client_id(handler, resource):
    """RFC 6749 §2.3.1: with Basic credentials the client id need not repeat in the body.

    The SDK's token/revocation request models require a form client_id, so copy it from the
    Basic header when the body omits it. The secret is still verified by the authenticator.
    """

    async def endpoint(request: Request) -> Response:
        if request.url.path == "/token":
            await request.body()
            form = await request.form()
            if any(v != resource for v in form.getlist("resource")):
                return JSONResponse({"error": "invalid_target"}, status_code=400)
        header = request.headers.get("authorization", "")
        if header.startswith("Basic ") and "application/x-www-form-urlencoded" in request.headers.get(
            "content-type", ""
        ):
            body = await request.body()
            fields = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
            if not any(key == "client_id" for key, _ in fields):
                try:
                    user = unquote(base64.b64decode(header[6:], validate=True).decode().partition(":")[0])
                except (ValueError, UnicodeDecodeError, binascii.Error):
                    user = ""
                if user:
                    body = urlencode([*fields, ("client_id", user)]).encode()
                    sent = False

                    async def receive():
                        nonlocal sent
                        if sent:
                            return {"type": "http.disconnect"}
                        sent = True
                        return {"type": "http.request", "body": body, "more_body": False}

                    scope = {
                        **request.scope,
                        "headers": [(k, v) for k, v in request.scope["headers"] if k != b"content-length"]
                        + [(b"content-length", str(len(body)).encode())],
                    }
                    request = Request(scope, receive)
        return await handler(request)

    return endpoint


def http_app(settings: Settings, prefix, make_server):
    store = Store(settings.data_dir / "auth.db")
    provider = Provider(settings, store)
    login = Login(provider, prefix)
    auth = AuthSettings(
        issuer_url=settings.issuer, resource_server_url=settings.resource, validate_token_resource=True
    )
    server = make_server(login=login, auth=auth, token_verifier=ProviderTokenVerifier(provider))
    registration = ClientRegistrationOptions(
        enabled=True, valid_scopes=settings.scopes, default_scopes=settings.scopes
    )
    metadata = build_metadata(auth.issuer_url, None, registration, RevocationOptions(enabled=True))
    # Public clients authenticate via PKCE without a client secret.
    metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post", "client_secret_basic"]
    metadata.revocation_endpoint_auth_methods_supported = metadata.token_endpoint_auth_methods_supported
    authenticator = HashedClientAuthenticator(provider)
    authorize_handler = AuthorizationHandler(provider)
    issuer_path = settings.base_path

    async def authorize(request: Request) -> Response:
        holder: dict[str, str] = {}
        reset = authorize_cookie.set(holder)
        try:
            response = await authorize_handler.handle(request)
        finally:
            authorize_cookie.reset(reset)
        if holder:
            login.attach_cookie(response, holder["pending"], holder["cookie"])
        return response

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True})

    routes = [
        Route(
            "/.well-known/oauth-authorization-server" + issuer_path,
            endpoint=cors(request_response(MetadataHandler(metadata).handle), ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        ),
        Route("/authorize", endpoint=limited(authorize), methods=["GET", "POST"]),
        Route(
            "/token",
            endpoint=cors(
                limited(basic_client_id(TokenHandler(provider, authenticator).handle, settings.resource)),
                ["POST", "OPTIONS"],
            ),
            methods=["POST", "OPTIONS"],
        ),
        Route(
            "/register",
            endpoint=cors(limited(RegistrationHandler(provider, registration).handle), ["POST", "OPTIONS"]),
            methods=["POST", "OPTIONS"],
        ),
        Route(
            "/revoke",
            endpoint=cors(
                limited(
                    basic_client_id(RevocationHandler(provider, authenticator).handle, settings.resource)
                ),
                ["POST", "OPTIONS"],
            ),
            methods=["POST", "OPTIONS"],
        ),
        Route("/login", endpoint=login.show, methods=["GET"]),
        Route("/login/start", endpoint=limited(login.start), methods=["POST"]),
        Route("/health", endpoint=health, methods=["GET"]),
    ]
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*"]
    public = urlsplit(settings.issuer)
    hosts.append(public.netloc)
    origins.append(f"{public.scheme}://{public.netloc}")
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )
    app = server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        max_request_body_size=MCP_BODY_LIMIT,
        transport_security=security,
    )
    app.router.routes.extend(routes)

    original_lifespan = app.router.lifespan_context

    async def maintain():
        while True:
            await asyncio.sleep(60)
            await login.cleanup()

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application) as state:
            await login.cleanup()
            task = asyncio.create_task(maintain())
            try:
                yield state
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                for rid in list(provider.pending):
                    await login.discard(rid)
                store.db.close()

    app.router.lifespan_context = lifespan
    return RateLimit(app)

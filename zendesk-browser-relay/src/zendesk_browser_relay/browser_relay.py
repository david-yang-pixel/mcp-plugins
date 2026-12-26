from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from .coordination import TicketRunCoordinator
from .feishu_notifications import FeishuStatusNotifier
from .login_automation import generate_totp_code
from .schemas import PrepareResponse, SendRequest, SendResponse, SessionResponse
from .settings import Settings

logger = logging.getLogger("uvicorn.error")

CHROMIUM_LAUNCH_ARGS = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
)

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})

LOGIN_URL_MARKERS = (
    "/auth/",
    "/login",
    "/signin",
    "return_to=",
)

DEFAULT_COMPOSER_SELECTORS = (
    '[data-test-id="omnicomposer-plain-text-ckeditor"]',
    '[data-test-id="rich-text-editor"] [contenteditable="true"]',
    '[contenteditable="true"][role="textbox"]',
    'div[contenteditable="true"]',
    "textarea",
)

DEFAULT_SEND_SELECTORS = (
    '[data-test-id="omnichannel-omnicomposer-send-button"]',
    '[data-test-id="composer-send-button"]',
    'button[data-test-id="submit_button"]',
    'button[aria-label="Send"]',
    'button[aria-label="发送"]',
    'button:has-text("Send")',
    'button:has-text("发送")',
    '[role="button"]:has-text("Send")',
    '[role="button"]:has-text("发送")',
)

CHANNEL_SWITCHER_SELECTOR = '[data-test-id="omnichannel-channel-switcher-button"]'
NATIVE_MESSAGING_MENU_ITEM_SELECTOR = (
    '[data-test-id="omnichannel-channel-switcher-menuitem-native_messaging"]'
)
NATIVE_MESSAGING_LABELS = ("消息传送", "messaging", "message")
COMPOSER_MODE_SWITCHER_SELECTORS = (
    'button:has-text("内部注释")',
    '[role="button"]:has-text("内部注释")',
    'button:has-text("Internal note")',
    '[role="button"]:has-text("Internal note")',
    'button:has-text("消息传送")',
    '[role="button"]:has-text("消息传送")',
    'button:has-text("Messaging")',
    '[role="button"]:has-text("Messaging")',
)
COMPOSER_MODE_MESSAGING_SELECTORS = (
    '[role="menuitem"]:has-text("消息传送")',
    '[role="option"]:has-text("消息传送")',
    'button:has-text("消息传送")',
    '[role="menuitem"]:has-text("Messaging")',
    '[role="option"]:has-text("Messaging")',
    'button:has-text("Messaging")',
)

EMAIL_INPUT_SELECTORS = (
    'input[type="email"]',
    'input[name="email"]',
    'input[name="user[email]"]',
    "input#user_email",
)
PASSWORD_INPUT_SELECTORS = (
    'input[type="password"]',
    'input[name="password"]',
    'input[name="user[password]"]',
    "input#user_password",
)
OTP_INPUT_SELECTORS = (
    'input[autocomplete="one-time-code"]',
    'input[name="otp"]',
    'input[name*="otp"]',
    'input[name*="code"]',
    'input[id*="otp"]',
    'input[id*="code"]',
    'input[type="tel"]',
)
SUBMIT_SELECTORS = (
    'button[type="submit"]',
    'input[type="submit"]',
    'button:has-text("Sign in")',
    'button:has-text("Log in")',
    'button:has-text("Continue")',
    'button:has-text("Next")',
    'button:has-text("Verify")',
    'button:has-text("登录")',
    'button:has-text("继续")',
    'button:has-text("下一步")',
    'button:has-text("验证")',
)


@dataclass(frozen=True)
class BrowserResult:
    ok: bool
    status: str
    current_url: Optional[str] = None
    error: Optional[str] = None


@dataclass(eq=False)
class _PreparedTab:
    """One prewarmed ticket tab inside the shared persistent context.

    ``task`` is the in-flight prepare; ``ready`` flips to True once the page
    shows the native messaging composer.  A ``/send`` checks a ready tab out of
    the pool before using it, so the janitor, eviction and release paths never
    touch a page that a send currently owns.
    """

    ticket_id: int
    created_at: float
    touched_at: float
    page: Any | None = None
    context: Any | None = None
    task: Optional["asyncio.Task[PrepareResponse]"] = None
    ready: bool = False


class ZendeskBrowserRelay:
    _RECYCLE_AFTER_USES = 200
    _RECYCLE_AFTER_SECONDS = 6 * 60 * 60
    # A /send that arrives while the same ticket is still being prepared waits
    # this long to adopt the in-flight prepare before superseding it.
    _PREPARE_ADOPT_TIMEOUT_SECONDS = 20.0
    _PREPARED_COMPOSER_PROBE_TIMEOUT_MS = 1_500
    _RETRYABLE_SEND_FAILURE_STAGES = frozenset(
        (
            "channel",
            "composer",
            "fill",
            "freshness",
            "send_button",
        )
    )

    def __init__(
        self,
        settings: Settings,
        coordinator: Optional[TicketRunCoordinator] = None,
        freshness_checker: Any | None = None,
        feishu_notifier: FeishuStatusNotifier | None = None,
    ):
        self._settings = settings
        self._coordinator = coordinator
        self._freshness_checker = freshness_checker
        self._feishu_notifier = feishu_notifier
        self._lock: Optional[asyncio.Lock] = None
        self._playwright_manager: Any | None = None
        self._playwright: Any | None = None
        self._context: Any | None = None
        self._context_started_at = 0.0
        self._context_uses = 0
        self._last_readiness_status: str | None = None
        self._last_notified_readiness_status: str | None = None
        self._auto_login_failures = 0
        self._next_auto_login_at = 0.0
        self._login_recovery_active = False
        # Prewarmed ticket tabs keyed by ticket_id in LRU order (oldest first).
        self._prepared: OrderedDict[int, _PreparedTab] = OrderedDict()
        # Keeps the persistent context alive when every ticket tab is closed.
        self._anchor_page: Any | None = None
        # Sends waiting for the browser lock; prepares yield to them.
        self._sends_waiting = 0

    async def check_session(self) -> SessionResponse:
        async with self._get_lock():
            try:
                result = await asyncio.wait_for(
                    self._with_page(self._check_session_page, count_use=True),
                    timeout=self._settings.zendesk_browser_operation_timeout_seconds,
                )
            except TimeoutError:
                await self._close_context(reason="operation_timeout")
                result = BrowserResult(
                    ok=False,
                    status="unknown",
                    error="operation_timeout",
                )
        return SessionResponse(
            ok=result.ok, status=result.status, current_url=result.current_url
        )

    async def check_readiness(self) -> SessionResponse:
        """Verify the session and independently recover expired authentication."""
        lock = self._get_lock()
        if lock.locked():
            if self._login_recovery_active:
                return SessionResponse(ok=False, status="login_required")
            # A send owns the single persistent page. Waiting here would make
            # the control plane mistake normal serialized browser work for a
            # failed dependency.
            return SessionResponse(ok=True, status="busy")
        async with lock:
            try:
                result = await asyncio.wait_for(
                    self._with_page(
                        self._check_and_recover_readiness_page,
                        count_use=False,
                    ),
                    timeout=self._settings.zendesk_browser_operation_timeout_seconds,
                )
            except TimeoutError:
                # Drop the timed-out context before another request can launch
                # a replacement on the same profile.
                await self._close_context(reason="readiness_timeout")
                result = BrowserResult(
                    ok=False,
                    status="unknown",
                    error="operation_timeout",
                )
            except Exception as exc:  # noqa: BLE001 - readiness must fail closed.
                logger.warning(
                    "browser_relay_readiness_failed error_type=%s",
                    type(exc).__name__,
                )
                result = BrowserResult(
                    ok=False, status="unknown", error=type(exc).__name__
                )
        await self._notify_readiness_transition(result.status)
        return SessionResponse(ok=result.ok, status=result.status)

    async def _check_and_recover_readiness_page(self, page: Page) -> BrowserResult:
        result = await self._check_readiness_page(page)
        if result.status == "logged_in":
            self._reset_auto_login_backoff()
            return result
        if result.status != "login_required":
            return result
        return await self._recover_login_if_due(page, observed=result)

    async def _recover_login_if_due(
        self,
        page: Page,
        *,
        observed: BrowserResult,
    ) -> BrowserResult:
        if (
            not self._settings.zendesk_session_supervisor_enabled
            or not self._settings.auto_login_configured
        ):
            return observed
        now = time.monotonic()
        if now < self._next_auto_login_at:
            return observed

        logger.warning(
            "browser_relay_auto_login_attempt attempt=%s",
            self._auto_login_failures + 1,
        )
        self._login_recovery_active = True
        try:
            try:
                login_result = await asyncio.wait_for(
                    self._try_auto_login(page),
                    timeout=self._settings.zendesk_auto_login_attempt_timeout_seconds,
                )
            except TimeoutError:
                login_result = BrowserResult(
                    ok=False,
                    status="login_required",
                    current_url=page.url,
                    error="TimeoutError",
                )
            if login_result.ok:
                verified = await self._check_readiness_page(page)
                if verified.ok and verified.status == "logged_in":
                    self._reset_auto_login_backoff()
                    logger.info("browser_relay_auto_login_recovered")
                    return verified
                login_result = verified
        finally:
            self._login_recovery_active = False

        self._auto_login_failures += 1
        initial = self._settings.zendesk_auto_login_initial_backoff_seconds
        maximum = max(
            initial,
            self._settings.zendesk_auto_login_max_backoff_seconds,
        )
        delay = min(initial * (2 ** (self._auto_login_failures - 1)), maximum)
        self._next_auto_login_at = now + delay
        logger.warning(
            "browser_relay_auto_login_failed attempt=%s retry_in_seconds=%s "
            "status=%s error_type=%s",
            self._auto_login_failures,
            delay,
            login_result.status,
            login_result.error or "none",
        )
        return login_result

    def _reset_auto_login_backoff(self) -> None:
        self._auto_login_failures = 0
        self._next_auto_login_at = 0.0

    async def send_message(self, request: SendRequest) -> SendResponse:
        started = time.perf_counter()
        # Never wait behind another ticket's prepare. A same-ticket prepare is
        # adopted (bounded) or superseded before taking the browser lock so a
        # prepare that needs the lock for login recovery cannot deadlock us.
        await self._settle_inflight_prepare(request.ticket_id)
        lock = self._get_lock()
        self._sends_waiting += 1
        try:
            await lock.acquire()
        finally:
            self._sends_waiting -= 1
        info: dict[str, Any] = {
            "reused_prepared_page": False,
            "prepared_fallback": None,
        }
        try:
            try:
                result, first_result, retried = await asyncio.wait_for(
                    self._send_message_with_optional_retry(request, info),
                    timeout=self._settings.zendesk_browser_operation_timeout_seconds,
                )
            except TimeoutError:
                await self._close_context(reason="send_timeout")
                result = BrowserResult(
                    ok=False,
                    status="send_failed",
                    error="operation_timeout",
                )
                first_result = result
                retried = False
            total_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.info(
                "browser_relay_send_timing ticket_id=%s status=%s total_ms=%s "
                "reused_context=%s context_uses=%s retried=%s first_status=%s "
                "first_error=%s reused_prepared_page=%s prepared_fallback=%s",
                request.ticket_id,
                result.status,
                total_ms,
                self._context_uses > 1,
                self._context_uses,
                retried,
                first_result.status if retried else None,
                first_result.error if retried else None,
                info["reused_prepared_page"],
                info["prepared_fallback"],
            )
        finally:
            lock.release()
        if result.ok:
            # Do not leave the ticket open (and the relay account "viewing")
            # after replying, even if a prepare raced in during the send.
            await self.release_prepared(request.ticket_id)
        await self._notify_send_status(request, result)
        return SendResponse(
            ok=result.ok,
            ticket_id=request.ticket_id,
            status=result.status,
            current_url=result.current_url,
            error=result.error,
        )

    async def _send_message_with_optional_retry(
        self,
        request: SendRequest,
        info: Optional[dict[str, Any]] = None,
    ) -> tuple[BrowserResult, BrowserResult, bool]:
        if info is None:
            info = {}
        prepared_result = await self._send_with_prepared_page(request, info)
        if prepared_result is not None:
            return prepared_result, prepared_result, False
        result = await self._send_message_once(request)
        first_result = result
        retried = False
        if self._should_retry_send(result):
            retried = True
            logger.warning(
                "browser_relay_send_retry ticket_id=%s status=%s error=%s",
                request.ticket_id,
                result.status,
                result.error,
            )
            await self._close_context(reason="send_retry")
            result = await self._send_message_once(request)
        return result, first_result, retried

    async def recycle_context_if_over_memory_limit(self) -> bool:
        limit_mb = self._settings.zendesk_browser_memory_limit_mb
        if limit_mb <= 0:
            return False
        rss_mb = profile_chromium_rss_mb(self._settings.zendesk_profile_dir)
        if rss_mb <= limit_mb:
            return False
        async with self._get_lock():
            if self._context is None:
                return False
            refreshed = profile_chromium_rss_mb(self._settings.zendesk_profile_dir)
            if refreshed <= limit_mb:
                return False
            await self._close_context(reason="memory_limit")
            return True

    async def _notify_send_status(self, request: SendRequest, result: BrowserResult) -> None:
        if self._feishu_notifier is None:
            return
        try:
            await asyncio.wait_for(
                self._feishu_notifier.notify_send(
                    ticket_id=request.ticket_id,
                    status=result.status,
                    body=request.body if result.status == "sent" else "",
                    error=result.error or "",
                ),
                timeout=6.0,
            )
        except Exception as exc:
            logger.warning(
                "feishu_status_notification_failed ticket_id=%s status=%s error_type=%s",
                request.ticket_id,
                result.status,
                type(exc).__name__,
            )

    async def _send_message_once(self, request: SendRequest) -> BrowserResult:
        return await self._with_page(
            lambda page: self._send_message_page(page, request)
        )

    def _should_retry_send(self, result: BrowserResult) -> bool:
        # _send_message_page already attempted configured auto-login. Repeating
        # the same invalid credentials in a fresh context only delays the
        # fail-closed response and can amplify account lockout risk.
        if result.status == "login_required":
            return False
        if result.status != "send_failed" or not result.error:
            return False
        _, separator, stage = result.error.partition(":")
        if not separator:
            return False
        return stage in self._RETRYABLE_SEND_FAILURE_STAGES

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _with_page(self, operation, *, count_use: bool = True):
        context = await self._get_or_create_context()
        if count_use:
            self._context_uses += 1
        page = await context.new_page()
        try:
            result = operation(page)
            if inspect.isawaitable(result):
                return await result
            return result
        except Exception:
            if self._page_is_closed(page):
                await self._close_context(reason="page_closed")
            raise
        finally:
            await self._close_page(page)

    async def _get_or_create_context(self):
        self._settings.zendesk_profile_dir.mkdir(parents=True, exist_ok=True)
        if await self._should_rebuild_context():
            await self._close_context(reason="scheduled_recycle")
        if self._context is None:
            # A timed-out driver may still be exiting. Never stack another
            # persistent browser on the same profile, even if its RSS is tiny.
            owners, _ = _profile_chromium_usage(self._settings.zendesk_profile_dir)
            if owners:
                logger.warning("browser_relay_profile_busy owners=%s", owners)
                raise RuntimeError("Browser profile is still in use")
            try:
                await self._launch_context()
            except (Exception, asyncio.CancelledError):
                # Launch can be interrupted after spawning Chrome but before
                # Playwright returns a context (or during anchor setup).
                await self._close_context(reason="launch_failed", stop_playwright=True)
                raise
        return self._context

    async def _ensure_playwright(self) -> None:
        if self._playwright is not None:
            return
        self._playwright_manager = async_playwright()
        self._playwright = await self._playwright_manager.start()

    async def _launch_context(self) -> None:
        started = time.perf_counter()
        await self._ensure_playwright()
        launch_options = {
            "user_data_dir": str(self._settings.zendesk_profile_dir.resolve()),
            "headless": self._settings.zendesk_headless,
            "args": list(CHROMIUM_LAUNCH_ARGS),
        }
        if self._settings.zendesk_proxy_server:
            launch_options["proxy"] = {"server": self._settings.zendesk_proxy_server}
        self._context = await self._playwright.chromium.launch_persistent_context(
            **launch_options,
        )
        self._context.set_default_timeout(self._settings.zendesk_navigation_timeout_ms)
        await self._install_resource_blocking(self._context)
        await self._adopt_anchor_page(self._context)
        self._context_started_at = time.monotonic()
        self._context_uses = 0
        logger.info(
            "browser_relay_context_ready launch_context_ms=%s headless=%s",
            round((time.perf_counter() - started) * 1000, 1),
            self._settings.zendesk_headless,
        )

    async def _adopt_anchor_page(self, context) -> None:
        """Keep exactly one blank page so closing ticket tabs never ends the
        persistent context (Chromium may exit when its last page closes)."""
        existing = list(getattr(context, "pages", []) or [])
        anchor = existing[0] if existing else None
        for extra in existing[1:]:
            await self._close_page(extra)
        if anchor is None:
            anchor = await context.new_page()
        self._anchor_page = anchor
        try:
            if getattr(anchor, "url", "about:blank") != "about:blank":
                await anchor.goto("about:blank")
        except PlaywrightError:
            pass

    async def _ensure_anchor_page(self) -> None:
        context = self._context
        if context is None:
            return
        anchor = self._anchor_page
        if anchor is not None and not self._page_is_closed(anchor):
            return
        try:
            page = await context.new_page()
        except Exception as exc:  # noqa: BLE001 - anchor is best effort.
            logger.warning(
                "browser_relay_anchor_page_failed error_type=%s",
                type(exc).__name__,
            )
            return
        if self._context is context:
            self._anchor_page = page

    async def _install_resource_blocking(self, context) -> None:
        async def handler(route, request):
            if request.resource_type in BLOCKED_RESOURCE_TYPES:
                await route.abort()
                return
            await route.continue_()

        await context.route("**/*", handler)

    async def _should_rebuild_context(self) -> bool:
        if self._context is None:
            return False
        if self._context_uses >= self._RECYCLE_AFTER_USES:
            return True
        if (
            self._context_started_at
            and time.monotonic() - self._context_started_at
            >= self._RECYCLE_AFTER_SECONDS
        ):
            return True
        return False

    def _page_is_closed(self, page: Page) -> bool:
        is_closed = getattr(page, "is_closed", None)
        if callable(is_closed):
            return bool(is_closed())
        return False

    async def _close_page(self, page: Page) -> None:
        if self._page_is_closed(page):
            return
        timeout = self._settings.zendesk_context_close_timeout_seconds
        try:
            await asyncio.wait_for(page.close(), timeout=timeout)
        except TimeoutError:
            logger.warning("browser_relay_page_close_timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - close must not mask the caller.
            logger.warning(
                "browser_relay_page_close_failed error_type=%s",
                type(exc).__name__,
            )

    async def _stop_playwright(self, timeout: float) -> None:
        playwright = self._playwright
        manager = self._playwright_manager
        self._playwright = None
        self._playwright_manager = None
        try:
            stop = getattr(playwright, "stop", None)
        except AttributeError:
            stop = None
        try:
            if callable(stop):
                await asyncio.wait_for(stop(), timeout=timeout)
            elif manager is not None:
                exit_manager = getattr(manager, "__aexit__", None)
                if callable(exit_manager):
                    await exit_manager(None, None, None)
        except TimeoutError:
            logger.warning("browser_relay_playwright_stop_timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - stopping the driver is best effort.
            logger.warning(
                "browser_relay_playwright_stop_failed error_type=%s",
                type(exc).__name__,
            )

    async def _close_context(
        self,
        *,
        reason: Literal[
            "shutdown",
            "scheduled_recycle",
            "launch_failed",
            "page_closed",
            "operation_timeout",
            "readiness_timeout",
            "send_timeout",
            "send_retry",
            "memory_limit",
        ] = "scheduled_recycle",
        stop_playwright: bool = False,
    ) -> None:
        context = self._context
        self._context = None
        self._context_started_at = 0.0
        self._context_uses = 0
        self._anchor_page = None
        timeout = self._settings.zendesk_context_close_timeout_seconds
        # Only a confirmed clean close permits reusing this driver. This
        # also covers cancellation during prepared-tab teardown.
        closed = context is None
        try:
            await self._drop_prepared_tabs(reason=reason)
            if context is not None:
                logger.info("browser_relay_context_close reason=%s", reason)
                try:
                    await asyncio.wait_for(context.close(), timeout=timeout)
                    closed = True
                except TimeoutError:
                    logger.warning(
                        "browser_relay_context_close_timeout reason=%s",
                        reason,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep going to stop().
                    logger.warning(
                        "browser_relay_context_close_failed reason=%s error_type=%s",
                        reason,
                        type(exc).__name__,
                    )
        finally:
            if stop_playwright or not closed:
                await self._stop_playwright(timeout)

    async def close(self) -> None:
        async with self._get_lock():
            await self._close_context(reason="shutdown", stop_playwright=True)

    # ------------------------------------------------------------------
    # Ticket-page prewarm pool
    # ------------------------------------------------------------------

    def prepared_ticket_ids(self) -> list[int]:
        """Ticket IDs with a ready or in-flight prepared tab (LRU order)."""
        return list(self._prepared)

    def _ticket_url(self, ticket_id: int) -> str:
        return f"{self._settings.zendesk_base_url}/agent/tickets/{ticket_id}"

    def _ticket_url_matches(self, url: Optional[str], ticket_id: int) -> bool:
        parsed = urlparse(url or "")
        expected_host = urlparse(self._settings.zendesk_base_url).netloc.lower()
        if parsed.scheme != "https" or parsed.netloc.lower() != expected_host:
            return False
        path = parsed.path.rstrip("/")
        expected = f"/agent/tickets/{ticket_id}"
        return path == expected or path.startswith(expected + "/")

    def _prepare_response(
        self,
        ticket_id: int,
        status: str,
        *,
        ok: bool,
        reused_page: bool = False,
        current_url: Optional[str] = None,
        error: Optional[str] = None,
        timings: Optional[dict[str, float]] = None,
    ) -> PrepareResponse:
        return PrepareResponse(
            ok=ok,
            ticket_id=ticket_id,
            status=status,
            reused_page=reused_page,
            current_url=current_url,
            error=error,
            timings=timings,
        )

    async def prepare_ticket(self, ticket_id: int) -> PrepareResponse:
        """Open (read-only) and hydrate a ticket tab so a later /send can reuse it."""
        if not self._settings.zendesk_prewarm_enabled:
            return self._prepare_response(ticket_id, "disabled", ok=True)
        await self.expire_prepared_tabs()

        for _ in range(3):
            existing = self._prepared.get(ticket_id)
            if existing is None:
                break
            if existing.task is not None and not existing.task.done():
                result = await self._await_prepare_task(existing)
                if result.ok:
                    return result.model_copy(
                        update={"status": "already_prepared", "reused_page": True}
                    )
                return result
            if existing.ready:
                reason = await self._prepared_tab_unusable_reason(existing)
                if reason is None and self._prepared.get(ticket_id) is existing:
                    existing.touched_at = time.monotonic()
                    self._prepared.move_to_end(ticket_id)
                    return self._prepare_response(
                        ticket_id,
                        "already_prepared",
                        ok=True,
                        reused_page=True,
                        current_url=existing.page.url,
                    )
            if self._prepared.get(ticket_id) is existing:
                self._prepared.pop(ticket_id)
                await self._discard_prepared_tab(existing, reason="stale")
        else:
            return self._prepare_response(
                ticket_id, "busy", ok=False, error="prepare_contended"
            )

        # Capacity is checked and the new slot registered without awaiting in
        # between, so concurrent prepares cannot overfill the pool.
        max_tabs = self._settings.zendesk_prewarm_max_tabs
        overflow = len(self._prepared) - max_tabs + 1
        ready_entries = [entry for entry in self._prepared.values() if entry.ready]
        if overflow > len(ready_entries):
            # Every slot holds an in-flight prepare; never cancel another
            # ticket's prepare just to start this one.
            return self._prepare_response(
                ticket_id, "busy", ok=False, error="prewarm_pool_full"
            )
        victims = ready_entries[: max(0, overflow)]
        for victim in victims:
            self._prepared.pop(victim.ticket_id, None)
        now = time.monotonic()
        entry = _PreparedTab(ticket_id=ticket_id, created_at=now, touched_at=now)
        self._prepared[ticket_id] = entry
        entry.task = asyncio.create_task(
            self._run_prepare(entry),
            name=f"zendesk-prepare-{ticket_id}",
        )
        for victim in victims:
            await self._discard_prepared_tab(victim, reason="evicted")
        return await self._await_prepare_task(entry)

    async def _await_prepare_task(self, entry: _PreparedTab) -> PrepareResponse:
        task = entry.task
        assert task is not None
        # asyncio.wait never cancels the task, so a disconnected caller leaves
        # the prepare running for the follow-up /send.
        await asyncio.wait({task})
        if task.cancelled():
            return self._prepare_response(
                entry.ticket_id, "prepare_failed", ok=False, error="prepare_cancelled"
            )
        exc = task.exception()
        if exc is not None:
            return self._prepare_response(
                entry.ticket_id, "prepare_failed", ok=False, error=type(exc).__name__
            )
        return task.result()

    async def release_prepared(self, ticket_id: int) -> bool:
        """Close a prepared tab or cancel an in-flight prepare. Idempotent."""
        entry = self._prepared.pop(ticket_id, None)
        if entry is None:
            return False
        await self._cancel_prepare_task(entry)
        await self._discard_prepared_tab(entry, reason="released")
        return True

    async def expire_prepared_tabs(self) -> int:
        """Close ready tabs past their TTL or whose page/context died."""
        ttl = self._settings.zendesk_prewarm_ttl_seconds
        now = time.monotonic()
        victims: list[_PreparedTab] = []
        for ticket_id, entry in list(self._prepared.items()):
            if not entry.ready:
                continue
            if (
                now - entry.touched_at >= ttl
                or entry.page is None
                or self._page_is_closed(entry.page)
                or entry.context is not self._context
            ):
                self._prepared.pop(ticket_id, None)
                victims.append(entry)
        for entry in victims:
            await self._discard_prepared_tab(entry, reason="expired")
        return len(victims)

    async def _cancel_prepare_task(self, entry: _PreparedTab) -> None:
        task = entry.task
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.wait(
            {task}, timeout=self._settings.zendesk_context_close_timeout_seconds
        )

    async def _discard_prepared_tab(self, entry: _PreparedTab, *, reason: str) -> None:
        page = entry.page
        entry.page = None
        entry.ready = False
        if page is None:
            return
        if self._context is not None and entry.context is self._context:
            await self._ensure_anchor_page()
        await self._close_page(page)
        logger.info(
            "browser_relay_prepared_tab_closed ticket_id=%s reason=%s",
            entry.ticket_id,
            reason,
        )

    async def _drop_prepared_tabs(self, *, reason: str) -> None:
        """Cancel in-flight prepares and close pooled tabs (context teardown)."""
        current = asyncio.current_task()
        entries: list[_PreparedTab] = []
        for ticket_id, entry in list(self._prepared.items()):
            # A prepare that triggers a scheduled recycle keeps its slot; it
            # has no page yet and will open one in the new context.
            if entry.task is not None and entry.task is current:
                continue
            self._prepared.pop(ticket_id, None)
            entries.append(entry)
        pending = [
            entry.task
            for entry in entries
            if entry.task is not None and not entry.task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(
                pending,
                timeout=self._settings.zendesk_context_close_timeout_seconds,
            )
        for entry in entries:
            await self._discard_prepared_tab(entry, reason=f"context_{reason}")

    async def _settle_inflight_prepare(self, ticket_id: int) -> None:
        entry = self._prepared.get(ticket_id)
        if entry is None or entry.task is None or entry.task.done():
            return
        done, _ = await asyncio.wait(
            {entry.task}, timeout=self._PREPARE_ADOPT_TIMEOUT_SECONDS
        )
        if done:
            logger.info("browser_relay_send_adopted_prepare ticket_id=%s", ticket_id)
            return
        logger.warning("browser_relay_send_superseded_prepare ticket_id=%s", ticket_id)
        if self._prepared.get(ticket_id) is entry:
            self._prepared.pop(ticket_id, None)
        await self._cancel_prepare_task(entry)
        await self._discard_prepared_tab(entry, reason="superseded")

    async def _prepared_tab_unusable_reason(self, entry: _PreparedTab) -> Optional[str]:
        page = entry.page
        if page is None or self._page_is_closed(page):
            return "closed"
        if self._context is None or entry.context is not self._context:
            return "context_recycled"
        if (
            time.monotonic() - entry.touched_at
            >= self._settings.zendesk_prewarm_ttl_seconds
        ):
            return "expired"
        try:
            if not self._ticket_url_matches(page.url, entry.ticket_id):
                return "url_mismatch"
            if await self._is_login_required(page):
                return "login_required"
            composer = await self._first_visible_optional(
                page,
                self._native_composer_selectors(),
                timeout=self._PREPARED_COMPOSER_PROBE_TIMEOUT_MS,
            )
        except Exception as exc:  # noqa: BLE001 - any probe failure means "do not reuse".
            return f"probe_failed:{type(exc).__name__}"
        if composer is None:
            return "composer_missing"
        return None

    async def _send_with_prepared_page(
        self,
        request: SendRequest,
        info: dict[str, Any],
    ) -> BrowserResult | None:
        """Send on a prepared tab, or return None to use the fresh-goto flow."""
        if request.ticket_id not in self._prepared:
            return None
        # A scheduled recycle here drops the pool, which is the safe outcome.
        await self._get_or_create_context()
        entry = self._prepared.get(request.ticket_id)
        if entry is None or not entry.ready:
            return None
        # Check the tab out so janitor/eviction/release cannot close it mid-send.
        self._prepared.pop(request.ticket_id, None)
        try:
            reason = await self._prepared_tab_unusable_reason(entry)
            if reason is not None:
                info["prepared_fallback"] = reason
                logger.info(
                    "browser_relay_prepared_page_fallback ticket_id=%s reason=%s",
                    request.ticket_id,
                    reason,
                )
                return None
            self._context_uses += 1
            result = await self._send_message_page(entry.page, request, prepared=True)
            if self._should_retry_send(result):
                # Nothing was clicked yet: discard the tab and redo the
                # existing fresh-navigation flow.
                info["prepared_fallback"] = result.error
                logger.warning(
                    "browser_relay_prepared_page_fallback ticket_id=%s reason=%s",
                    request.ticket_id,
                    result.error,
                )
                return None
            info["reused_prepared_page"] = True
            return result
        finally:
            await self._discard_prepared_tab(entry, reason="checked_out")

    async def _yield_to_pending_sends(self) -> None:
        while self._sends_waiting > 0:
            await asyncio.sleep(0.05)

    async def _run_prepare(self, entry: _PreparedTab) -> PrepareResponse:
        ticket_id = entry.ticket_id
        timings: dict[str, float] = {}
        state = {"stage": "context"}
        started = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                self._run_prepare_steps(entry, timings, state),
                timeout=self._settings.zendesk_prewarm_timeout_seconds,
            )
        except asyncio.CancelledError:
            await self._abandon_prepare(entry, reason="cancelled")
            raise
        except TimeoutError:
            result = self._prepare_response(
                ticket_id,
                "prepare_failed",
                ok=False,
                error=f"prepare_timeout:{state['stage']}",
            )
        except Exception as exc:  # noqa: BLE001 - prepare is best effort.
            result = self._prepare_response(
                ticket_id,
                "prepare_failed",
                ok=False,
                error=f"{type(exc).__name__}:{state['stage']}",
            )
        timings["total_ms"] = round((time.perf_counter() - started) * 1000, 1)
        if not result.ok:
            current_url = result.current_url
            if current_url is None and entry.page is not None:
                current_url = getattr(entry.page, "url", None)
            await self._abandon_prepare(entry, reason=result.status)
            result = result.model_copy(update={"current_url": current_url})
        logger.info(
            "browser_relay_prepare_timing ticket_id=%s status=%s error=%s timings=%s",
            ticket_id,
            result.status,
            result.error,
            timings,
        )
        return result.model_copy(update={"timings": timings})

    async def _abandon_prepare(self, entry: _PreparedTab, *, reason: str) -> None:
        if self._prepared.get(entry.ticket_id) is entry:
            self._prepared.pop(entry.ticket_id, None)
        await self._discard_prepared_tab(entry, reason=f"prepare_{reason}")

    async def _run_prepare_steps(
        self,
        entry: _PreparedTab,
        timings: dict[str, float],
        state: dict[str, str],
    ) -> PrepareResponse:
        """Strictly read-only: navigate and hydrate, never fill or click Send."""
        ticket_id = entry.ticket_id
        ticket_url = self._ticket_url(ticket_id)
        released = self._prepare_response(
            ticket_id, "prepare_failed", ok=False, error="prepare_released"
        )

        await self._yield_to_pending_sends()
        started = time.perf_counter()
        # Hold the lifecycle lock only to obtain the context and open a tab;
        # the slow navigation below runs without it so /send is never blocked.
        async with self._get_lock():
            if self._prepared.get(ticket_id) is not entry:
                return released
            context = await self._get_or_create_context()
            if self._prepared.get(ticket_id) is not entry:
                return released
            self._context_uses += 1
            page = await context.new_page()
            entry.page = page
            entry.context = context
        timings["context_ms"] = round((time.perf_counter() - started) * 1000, 1)

        state["stage"] = "goto"
        started = time.perf_counter()
        try:
            await page.goto(ticket_url, wait_until="domcontentloaded")
        except PlaywrightError:
            pass
        timings["goto_ms"] = round((time.perf_counter() - started) * 1000, 1)

        if await self._is_login_required(page):
            state["stage"] = "login"
            started = time.perf_counter()
            login = await self._recover_login_for_prepare(page, ticket_url)
            timings["login_ms"] = round((time.perf_counter() - started) * 1000, 1)
            if not login.ok:
                return self._prepare_response(
                    ticket_id,
                    "login_required",
                    ok=False,
                    current_url=page.url,
                    error=login.error,
                )

        state["stage"] = "channel"
        started = time.perf_counter()
        await self._ensure_native_messaging_channel(page)
        timings["channel_ms"] = round((time.perf_counter() - started) * 1000, 1)

        state["stage"] = "composer"
        started = time.perf_counter()
        await self._ensure_native_composer_mode(page)
        await self._first_visible(page, self._native_composer_selectors())
        timings["composer_ms"] = round((time.perf_counter() - started) * 1000, 1)

        if not self._ticket_url_matches(page.url, ticket_id):
            return self._prepare_response(
                ticket_id,
                "prepare_failed",
                ok=False,
                current_url=page.url,
                error="unexpected_url",
            )
        if self._prepared.get(ticket_id) is not entry or entry.context is not self._context:
            return released
        entry.ready = True
        entry.touched_at = time.monotonic()
        return self._prepare_response(
            ticket_id, "prepared", ok=True, current_url=page.url
        )

    async def _recover_login_for_prepare(self, page: Page, ticket_url: str) -> BrowserResult:
        """Recover an expired session under the lifecycle lock, honoring the
        auto-login backoff so speculative prepares cannot hammer the login."""
        async with self._get_lock():
            # Another request may already have recovered the shared session.
            try:
                await page.goto(ticket_url, wait_until="domcontentloaded")
            except PlaywrightError:
                pass
            if await self._is_login_required(page):
                recovered = await self._recover_login_if_due(
                    page,
                    observed=BrowserResult(
                        ok=False,
                        status="login_required",
                        current_url=page.url,
                        error="login_required",
                    ),
                )
                if not recovered.ok:
                    return recovered
                try:
                    await page.goto(ticket_url, wait_until="domcontentloaded")
                except PlaywrightError:
                    pass
        if await self._is_login_required(page):
            return BrowserResult(
                ok=False,
                status="login_required",
                current_url=page.url,
                error="login_required",
            )
        return BrowserResult(ok=True, status="logged_in", current_url=page.url)

    async def _check_session_page(self, page: Page) -> BrowserResult:
        dashboard_url = f"{self._settings.zendesk_base_url}/agent/dashboard"
        try:
            await page.goto(dashboard_url, wait_until="domcontentloaded")
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightError:
            pass

        current_url = page.url
        if await self._is_login_required(page):
            login_result = await self._try_auto_login(page)
            if login_result.ok:
                return login_result
            return BrowserResult(
                ok=False, status="login_required", current_url=current_url
            )
        return BrowserResult(ok=True, status="logged_in", current_url=current_url)

    async def _check_readiness_page(self, page: Page) -> BrowserResult:
        dashboard_url = f"{self._settings.zendesk_base_url}/agent/dashboard"
        nav_timeout = self._settings.zendesk_readiness_navigation_timeout_ms
        try:
            await page.goto(
                dashboard_url,
                wait_until="domcontentloaded",
                timeout=nav_timeout,
            )
            await page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except PlaywrightError:
            pass
        if await self._is_login_required(page):
            return BrowserResult(
                ok=False,
                status="login_required",
                current_url=page.url,
            )
        return BrowserResult(ok=True, status="logged_in", current_url=page.url)

    async def _notify_readiness_transition(self, status: str) -> None:
        previous = self._last_readiness_status
        self._last_readiness_status = status
        if self._feishu_notifier is None:
            return
        if previous is None and status == "logged_in":
            self._last_notified_readiness_status = status
            return
        if self._last_notified_readiness_status == status:
            return
        try:
            await asyncio.wait_for(
                self._feishu_notifier.notify_readiness(status=status),
                timeout=6.0,
            )
            self._last_notified_readiness_status = status
        except Exception as exc:  # noqa: BLE001 - notification is best effort.
            logger.warning(
                "feishu_readiness_notification_failed status=%s error_type=%s",
                status,
                type(exc).__name__,
            )

    async def _send_message_page(
        self,
        page: Page,
        request: SendRequest,
        *,
        prepared: bool = False,
    ) -> BrowserResult:
        ticket_url = self._ticket_url(request.ticket_id)
        timings: dict[str, float] = {}
        total_started = time.perf_counter()
        if prepared:
            # The caller verified URL, login state and composer visibility.
            timings["goto_ms"] = 0.0
        else:
            try:
                started = time.perf_counter()
                await page.goto(ticket_url, wait_until="domcontentloaded")
                timings["goto_ms"] = round((time.perf_counter() - started) * 1000, 1)
            except PlaywrightError:
                pass

            if await self._is_login_required(page):
                login_result = await self._try_auto_login(page)
                if not login_result.ok:
                    return BrowserResult(
                        ok=False, status="login_required", current_url=page.url
                    )
                try:
                    started = time.perf_counter()
                    await page.goto(ticket_url, wait_until="domcontentloaded")
                    timings["goto_after_login_ms"] = round(
                        (time.perf_counter() - started) * 1000, 1
                    )
                except PlaywrightError:
                    pass

        try:
            stage = "channel"
            started = time.perf_counter()
            await self._ensure_native_messaging_channel(page)
            timings["channel_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage = "composer"
            started = time.perf_counter()
            await self._ensure_native_composer_mode(page)
            composer = await self._first_visible(
                page, self._native_composer_selectors()
            )
            timings["composer_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage = "fill"
            started = time.perf_counter()
            await composer.click()
            await self._fill_composer_preserving_paragraphs(
                page,
                composer,
                request.body,
            )
            timings["fill_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage = "freshness"
            started = time.perf_counter()
            freshness = await self._check_freshness_before_send(request)
            timings["freshness_ms"] = round((time.perf_counter() - started) * 1000, 1)
            if freshness is not None and not freshness.ok:
                try:
                    await composer.fill("")
                except PlaywrightError:
                    pass
                timings["total_page_ms"] = round(
                    (time.perf_counter() - total_started) * 1000, 1
                )
                logger.info(
                    "browser_relay_send_page_timing ticket_id=%s status=%s "
                    "reused_prepared_page=%s timings=%s",
                    request.ticket_id,
                    freshness.status,
                    prepared,
                    timings,
                )
                return freshness
            stage = "send_button"
            started = time.perf_counter()
            send_button = await self._first_visible_optional(
                page,
                self._send_selectors(),
                timeout=700,
            )
            timings["send_button_ms"] = round((time.perf_counter() - started) * 1000, 1)
            stage = "click"
            started = time.perf_counter()
            if send_button is not None:
                await send_button.click()
            else:
                await composer.press("Control+Enter")
            await page.wait_for_timeout(2_000)
            timings["click_ms"] = round((time.perf_counter() - started) * 1000, 1)
            timings["total_page_ms"] = round(
                (time.perf_counter() - total_started) * 1000, 1
            )
            stage = "confirm"
            if await self._locator_contains_text(composer, request.body):
                logger.warning(
                    "browser_relay_send_not_confirmed ticket_id=%s "
                    "reused_prepared_page=%s timings=%s",
                    request.ticket_id,
                    prepared,
                    timings,
                )
                return BrowserResult(
                    ok=False,
                    status="send_not_confirmed",
                    current_url=page.url,
                    error="composer_still_contains_body",
                )
            logger.info(
                "browser_relay_send_page_timing ticket_id=%s status=sent "
                "reused_prepared_page=%s timings=%s",
                request.ticket_id,
                prepared,
                timings,
            )
            return BrowserResult(ok=True, status="sent", current_url=page.url)
        except PlaywrightError as exc:
            timings["total_page_ms"] = round(
                (time.perf_counter() - total_started) * 1000, 1
            )
            error = f"{type(exc).__name__}:{stage}"
            logger.warning(
                "browser_relay_send_page_failed ticket_id=%s status=send_failed "
                "error=%s stage=%s message=%s reused_prepared_page=%s timings=%s",
                request.ticket_id,
                type(exc).__name__,
                stage,
                str(exc)[:500],
                prepared,
                timings,
            )
            return BrowserResult(
                ok=False,
                status="send_failed",
                current_url=page.url,
                error=error,
            )

    async def _check_freshness_before_send(
        self,
        request: SendRequest,
    ) -> BrowserResult | None:
        """Ask zd-agent whether the reply is still fresh before clicking send."""
        if request.run_token is not None and self._coordinator is not None:
            assert request.snapshot_customer_last_message_id is not None
            assert request.snapshot_customer_message_count is not None
            local_check = self._coordinator.check(
                ticket_id=request.ticket_id,
                run_token=request.run_token,
                customer_last_message_id=request.snapshot_customer_last_message_id,
                customer_message_count=request.snapshot_customer_message_count,
            )
            if not local_check.is_current:
                return BrowserResult(
                    ok=False,
                    status="stale_context",
                    error=f"run_generation_{local_check.reason}"[:300],
                )

        if (
            self._freshness_checker is not None
            and request.snapshot_customer_message_count is not None
            and request.snapshot_customer_last_message_id is not None
        ):
            try:
                live_last_id, live_count = (
                    await self._freshness_checker.current_customer_cursor(
                        request.ticket_id
                    )
                )
            except Exception as exc:  # noqa: BLE001 - fail-closed boundary
                logger.warning(
                    "zendesk_mcp_freshness_failed ticket_id=%s error_type=%s",
                    request.ticket_id,
                    type(exc).__name__,
                )
                return BrowserResult(
                    ok=False,
                    status="freshness_check_failed",
                    error=type(exc).__name__,
                )
            cursor_matches = (
                live_last_id == request.snapshot_customer_last_message_id
                if live_last_id and request.snapshot_customer_last_message_id
                else (
                    live_last_id == request.snapshot_customer_last_message_id
                    and live_count == request.snapshot_customer_message_count
                )
            )
            if not cursor_matches:
                return BrowserResult(
                    ok=False,
                    status="stale_context",
                    error="live_customer_cursor_changed",
                )
            return None

        if self._settings.zendesk_mcp_url and self._freshness_checker is None:
            return BrowserResult(
                ok=False,
                status="freshness_check_failed",
                error="authorization_unavailable",
            )

        if (
            not request.freshness_check_url
            or not request.freshness_check_api_key
            or request.snapshot_customer_message_count is None
        ):
            return None

        payload = {
            "ticket_id": request.ticket_id,
            "snapshot_customer_message_count": request.snapshot_customer_message_count,
            "snapshot_customer_last_message_id": (
                request.snapshot_customer_last_message_id
            ),
        }
        headers = {"Authorization": f"Bearer {request.freshness_check_api_key}"}
        try:
            data = await asyncio.to_thread(
                self._post_freshness_check,
                request.freshness_check_url,
                headers,
                payload,
            )
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            return BrowserResult(
                ok=False,
                status="freshness_check_failed",
                error=type(exc).__name__,
            )

        if bool(data.get("continue_send")):
            return None
        return BrowserResult(
            ok=False,
            status="stale_context",
            error=str(data.get("reason") or "stale_context")[:300],
        )

    def _post_freshness_check(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, object],
    ) -> dict:
        body = json.dumps(payload).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={**headers, "Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=12) as response:
            raw = response.read().decode("utf-8")
        return json.loads(raw)

    async def _ensure_native_messaging_channel(self, page: Page) -> None:
        switcher = await self._first_visible_optional(
            page,
            (CHANNEL_SWITCHER_SELECTOR,),
            timeout=12_000,
        )
        if switcher is None:
            return

        current = (await switcher.inner_text()).strip().lower()
        if any(label in current for label in NATIVE_MESSAGING_LABELS):
            return

        await switcher.click()
        menu_item = page.locator(NATIVE_MESSAGING_MENU_ITEM_SELECTOR).first
        await menu_item.wait_for(state="visible", timeout=5_000)
        await menu_item.click()
        await page.wait_for_timeout(500)

    async def _ensure_native_composer_mode(self, page: Page) -> None:
        native_composer = await self._first_visible_optional(
            page,
            self._native_composer_selectors(),
            timeout=1_500,
        )
        if native_composer is not None:
            return

        switcher = await self._first_visible_optional(
            page,
            COMPOSER_MODE_SWITCHER_SELECTORS,
            timeout=2_000,
        )
        if switcher is not None:
            await switcher.click()
            item = await self._first_visible_optional(
                page,
                COMPOSER_MODE_MESSAGING_SELECTORS,
                timeout=3_000,
            )
            if item is not None:
                await item.click()
                await page.wait_for_timeout(500)

    async def _is_login_required(self, page: Page) -> bool:
        lowered_url = page.url.lower()
        if any(marker in lowered_url for marker in LOGIN_URL_MARKERS):
            return True
        password_inputs = await page.locator('input[type="password"]').count()
        email_inputs = await page.locator('input[type="email"]').count()
        return password_inputs > 0 or email_inputs > 0

    async def _try_auto_login(self, page: Page) -> BrowserResult:
        try:
            acted = False
            acted = await self._submit_credentials_if_present(page) or acted
            acted = await self._submit_totp_if_present(page) or acted
            if acted:
                try:
                    await page.wait_for_load_state("networkidle", timeout=15_000)
                except PlaywrightError:
                    pass
                await page.wait_for_timeout(1_000)

            if not acted or await self._is_login_required(page):
                return BrowserResult(
                    ok=False,
                    status="login_required",
                    current_url=page.url,
                    error="auto_login_incomplete",
                )
            return BrowserResult(ok=True, status="logged_in", current_url=page.url)
        except PlaywrightError as exc:
            return BrowserResult(
                ok=False,
                status="login_required",
                current_url=page.url,
                error=type(exc).__name__,
            )

    async def _submit_credentials_if_present(self, page: Page) -> bool:
        email = self._settings.zendesk_login_email
        password = self._settings.login_password_value
        if not email or not password:
            return False

        acted = False
        email_input = await self._first_visible_optional(
            page, EMAIL_INPUT_SELECTORS, timeout=2_000
        )
        password_input = await self._first_visible_optional(
            page,
            PASSWORD_INPUT_SELECTORS,
            timeout=2_000,
        )

        if email_input is not None and password_input is not None:
            await email_input.fill(email)
            await password_input.fill(password)
            await self._click_submit_if_present(page)
            await page.wait_for_timeout(2_000)
            return True

        if email_input is not None:
            await email_input.fill(email)
            await self._click_submit_if_present(page)
            await page.wait_for_timeout(1_000)
            acted = True

        password_input = await self._first_visible_optional(
            page, PASSWORD_INPUT_SELECTORS, timeout=5_000
        )
        if password_input is not None:
            await password_input.fill(password)
            await self._click_submit_if_present(page)
            await page.wait_for_timeout(2_000)
            acted = True

        return acted

    async def _submit_totp_if_present(self, page: Page) -> bool:
        secret = self._settings.totp_secret_value
        if not secret:
            return False

        otp_input = await self._first_visible_optional(
            page, OTP_INPUT_SELECTORS, timeout=5_000
        )
        if otp_input is None and "/mfa" in page.url.lower():
            otp_input = await self._first_visible_input(page, timeout=5_000)
        if otp_input is None:
            return False

        remaining = 30 - (int(time.time()) % 30)
        if remaining <= 5:
            await page.wait_for_timeout((remaining + 1) * 1000)

        await otp_input.fill(generate_totp_code(secret))
        await self._click_submit_if_present(page)
        await page.wait_for_timeout(2_000)
        return True

    async def _click_submit_if_present(self, page: Page) -> bool:
        submit = await self._first_visible_optional(
            page, SUBMIT_SELECTORS, timeout=2_000
        )
        if submit is None:
            return False
        await submit.click()
        return True

    def _composer_selectors(self) -> tuple[str, ...]:
        if self._settings.zendesk_composer_selector:
            return (
                self._settings.zendesk_composer_selector,
                *DEFAULT_COMPOSER_SELECTORS,
            )
        return DEFAULT_COMPOSER_SELECTORS

    def _native_composer_selectors(self) -> tuple[str, ...]:
        if self._settings.zendesk_composer_selector:
            return (
                self._settings.zendesk_composer_selector,
                DEFAULT_COMPOSER_SELECTORS[0],
            )
        return (DEFAULT_COMPOSER_SELECTORS[0],)

    def _send_selectors(self) -> tuple[str, ...]:
        if self._settings.zendesk_send_selector:
            return (self._settings.zendesk_send_selector, *DEFAULT_SEND_SELECTORS)
        return DEFAULT_SEND_SELECTORS

    async def _fill_composer_preserving_paragraphs(
        self,
        page: Page,
        composer,
        body: str,
    ) -> None:
        is_contenteditable = bool(
            await composer.evaluate("element => element.isContentEditable")
        )
        if not is_contenteditable:
            await composer.fill(body)
            return

        await composer.fill("")
        normalized_body = body.replace("\r\n", "\n").replace("\r", "\n")
        for part in re.split(r"(\n+)", normalized_body):
            if not part:
                continue
            if not part.startswith("\n"):
                await page.keyboard.insert_text(part)
                continue
            for _ in part:
                await page.keyboard.press("Shift+Enter")

    async def _first_visible(self, page: Page, selectors: tuple[str, ...]):
        last_error: Optional[PlaywrightError] = None
        for selector in selectors:
            locator = page.locator(selector).first
            try:
                await locator.wait_for(state="visible", timeout=5_000)
                return locator
            except PlaywrightError as exc:
                last_error = exc
        if last_error:
            raise last_error
        raise PlaywrightError("No selectors configured")

    async def _first_visible_optional(
        self,
        page: Page,
        selectors: tuple[str, ...],
        *,
        timeout: int,
    ):
        deadline = time.monotonic() + timeout / 1_000
        for selector in selectors:
            remaining_ms = int((deadline - time.monotonic()) * 1_000)
            if remaining_ms <= 0:
                break
            locator = page.locator(selector).first
            try:
                await locator.wait_for(state="visible", timeout=remaining_ms)
                return locator
            except PlaywrightError:
                continue
        return None

    async def _first_visible_input(self, page: Page, *, timeout: int):
        deadline = time.monotonic() + timeout / 1000
        while time.monotonic() < deadline:
            inputs = page.locator("input:not([type='hidden'])")
            for index in range(await inputs.count()):
                locator = inputs.nth(index)
                try:
                    if await locator.is_visible():
                        return locator
                except PlaywrightError:
                    continue
            await page.wait_for_timeout(200)
        return None

    async def _locator_contains_text(self, locator, text: str) -> bool:
        try:
            return text in (await locator.inner_text())
        except PlaywrightError:
            return False


def profile_chromium_rss_mb(profile_dir: Path) -> float:
    return _profile_chromium_usage(profile_dir)[1]


def _profile_chromium_usage(profile_dir: Path) -> tuple[int, float]:
    """Count profile owners and sum their process trees on Linux."""
    profile_arg = f"--user-data-dir={profile_dir.resolve()}".encode()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0, 0.0

    children: dict[int, list[int]] = {}
    rss_kb: dict[int, int] = {}
    browser_pids: set[int] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            pid = int(entry.name)
            args = (entry / "cmdline").read_bytes().split(b"\0")
            parent = None
            memory_kb = 0
            for line in (entry / "status").read_text(encoding="utf-8").splitlines():
                if line.startswith("PPid:"):
                    parent = int(line.split()[1])
                elif line.startswith("VmRSS:"):
                    memory_kb = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if profile_arg in args:
            browser_pids.add(pid)
        if parent is not None:
            children.setdefault(parent, []).append(pid)
        rss_kb[pid] = memory_kb

    total_kb = 0
    visited: set[int] = set()
    pending = list(browser_pids)
    while pending:
        pid = pending.pop()
        if pid in visited:
            continue
        visited.add(pid)
        total_kb += rss_kb.get(pid, 0)
        pending.extend(children.get(pid, ()))
    return len(browser_pids), total_kb / 1024.0

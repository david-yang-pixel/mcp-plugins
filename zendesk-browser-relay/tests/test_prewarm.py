import asyncio
import logging

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from zendesk_browser_relay.browser_relay import (
    CHANNEL_SWITCHER_SELECTOR,
    DEFAULT_COMPOSER_SELECTORS,
    DEFAULT_SEND_SELECTORS,
    ZendeskBrowserRelay,
)
from zendesk_browser_relay.prewarm_janitor import (
    prewarm_cleanup_interval_seconds,
    run_prepared_tab_janitor,
)
from zendesk_browser_relay.schemas import SendRequest
from zendesk_browser_relay.settings import Settings

BASE = "https://langgenius.zendesk.com"
COMPOSER = DEFAULT_COMPOSER_SELECTORS[0]
SEND_BUTTON = DEFAULT_SEND_SELECTORS[0]


def ticket_url(ticket_id):
    return f"{BASE}/agent/tickets/{ticket_id}"


class _Locator:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def nth(self, index):
        return self

    async def wait_for(self, *, state, timeout):
        if self._page.closed:
            raise PlaywrightError("Target page, context or browser has been closed")
        if self._selector == COMPOSER and self._page.composer_missing:
            raise PlaywrightTimeoutError("composer missing")
        return None

    async def click(self):
        self._page.actions.append(("click", self._selector))
        if self._selector == SEND_BUTTON:
            self._page.sent.append(self._page.composer_text)
            self._page.composer_text = ""

    async def fill(self, value):
        if self._page.fail_fill:
            raise PlaywrightTimeoutError("fill failed")
        self._page.actions.append(("fill", self._selector, value))
        if self._selector == COMPOSER:
            self._page.composer_text = value

    async def press(self, value):
        self._page.actions.append(("press", self._selector, value))

    async def evaluate(self, expression):
        return False

    async def inner_text(self):
        if self._selector == CHANNEL_SWITCHER_SELECTOR:
            return "Messaging"
        return self._page.composer_text

    async def count(self):
        return 0

    async def is_visible(self):
        return True


class _Keyboard:
    async def insert_text(self, value):
        return None

    async def press(self, value):
        return None


class _Page:
    def __init__(self, context):
        self._context = context
        self.url = "about:blank"
        self.closed = False
        self.close_count = 0
        self.gotos = []
        self.actions = []
        self.sent = []
        self.composer_text = ""
        self.composer_missing = False
        self.fail_fill = False
        self.keyboard = _Keyboard()

    def is_closed(self):
        return self.closed

    async def close(self):
        self.close_count += 1
        self.closed = True

    async def goto(self, url, *, wait_until=None):
        self._context.goto_started.setdefault(url, asyncio.Event()).set()
        gate = self._context.goto_gates.get(url)
        if gate is not None:
            await gate.wait()
        if self.closed:
            raise PlaywrightError("Target page, context or browser has been closed")
        self.gotos.append(url)
        self.url = self._context.redirects.get(url, url)

    async def wait_for_load_state(self, state, *, timeout):
        return None

    async def wait_for_timeout(self, timeout):
        return None

    def locator(self, selector):
        return _Locator(self, selector)


class _Context:
    def __init__(self):
        self.pages = [_Page(self)]
        self.created = []
        self.close_count = 0
        self.goto_gates = {}
        self.goto_started = {}
        self.redirects = {}

    def set_default_timeout(self, timeout):
        return None

    async def route(self, pattern, handler):
        return None

    async def new_page(self):
        page = _Page(self)
        self.pages.append(page)
        self.created.append(page)
        return page

    async def close(self):
        self.close_count += 1
        for page in self.pages:
            page.closed = True

    def open_pages(self):
        return [page for page in self.pages if not page.closed]

    def pages_for(self, ticket_id):
        return [p for p in self.created if ticket_url(ticket_id) in p.gotos]


class _Chromium:
    def __init__(self, contexts):
        self.contexts = list(contexts)
        self.launch_count = 0

    async def launch_persistent_context(self, **kwargs):
        self.launch_count += 1
        return self.contexts.pop(0)


class _Manager:
    def __init__(self, contexts):
        self.chromium = _Chromium(contexts)
        self.stop_count = 0

    async def start(self):
        return self

    async def stop(self):
        self.stop_count += 1


def make_relay(monkeypatch, tmp_path, *, contexts=1, **overrides):
    settings = Settings(
        relay_api_key="x" * 32,
        zendesk_profile_dir=tmp_path / "profile",
        **overrides,
    )
    relay = ZendeskBrowserRelay(settings)
    built = [_Context() for _ in range(contexts)]
    manager = _Manager(built)
    monkeypatch.setattr(
        "zendesk_browser_relay.browser_relay.async_playwright", lambda: manager
    )

    async def fresh(request):
        return None

    monkeypatch.setattr(relay, "_check_freshness_before_send", fresh)
    return relay, built, manager


async def wait_started(context, url):
    event = context.goto_started.setdefault(url, asyncio.Event())
    await asyncio.wait_for(event.wait(), timeout=2)


def assert_read_only(page):
    assert page.actions == []
    assert page.sent == []
    assert page.composer_text == ""


@pytest.mark.asyncio
async def test_prepare_disabled_opens_no_tab(monkeypatch, tmp_path):
    relay, _contexts, manager = make_relay(
        monkeypatch, tmp_path, zendesk_prewarm_enabled=False
    )

    result = await relay.prepare_ticket(101)

    assert result.ok is True
    assert result.status == "disabled"
    assert manager.chromium.launch_count == 0
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_prepare_is_read_only_and_idempotent(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)

    first = await relay.prepare_ticket(101)
    second = await relay.prepare_ticket(101)

    assert first.ok is True
    assert first.status == "prepared"
    assert first.reused_page is False
    assert first.current_url == ticket_url(101)
    assert "goto_ms" in first.timings
    assert second.ok is True
    assert second.status == "already_prepared"
    assert second.reused_page is True
    (page,) = context.created
    assert page.gotos == [ticket_url(101)]
    assert_read_only(page)
    assert relay.prepared_ticket_ids() == [101]


@pytest.mark.asyncio
async def test_send_reuses_prepared_page_and_releases_it(
    monkeypatch, tmp_path, caplog
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    (prepared_page,) = context.created
    anchor = context.pages[0]

    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        result = await relay.send_message(SendRequest(ticket_id=101, body="hello"))

    assert result.ok is True
    assert result.status == "sent"
    # No second navigation: the prepared page was reused directly.
    assert prepared_page.gotos == [ticket_url(101)]
    assert len(context.created) == 1
    assert prepared_page.sent and "hello" in prepared_page.sent[0]
    # The ticket tab is released, but the persistent context stays alive.
    assert prepared_page.closed is True
    assert context.close_count == 0
    assert anchor.closed is False
    assert context.open_pages() == [anchor]
    assert relay.prepared_ticket_ids() == []
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "reused_prepared_page=True" in messages
    assert "'goto_ms': 0.0" in messages


@pytest.mark.asyncio
async def test_pool_isolates_tickets_and_evicts_least_recently_used(
    monkeypatch, tmp_path
):
    relay, (context,), _ = make_relay(
        monkeypatch, tmp_path, zendesk_prewarm_max_tabs=2
    )

    await asyncio.gather(relay.prepare_ticket(1), relay.prepare_ticket(2))
    page_one = context.pages_for(1)[0]
    page_two = context.pages_for(2)[0]
    assert page_one is not page_two
    touched = await relay.prepare_ticket(1)
    third = await relay.prepare_ticket(3)

    assert touched.status == "already_prepared"
    assert third.status == "prepared"
    assert relay.prepared_ticket_ids() == [1, 3]
    assert page_two.closed is True
    assert page_one.closed is False
    assert context.close_count == 0


@pytest.mark.asyncio
async def test_pool_full_of_inflight_prepares_returns_busy(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(
        monkeypatch, tmp_path, zendesk_prewarm_max_tabs=1
    )
    await relay._get_or_create_context()
    context.goto_gates[ticket_url(1)] = asyncio.Event()
    slow = asyncio.create_task(relay.prepare_ticket(1))
    await wait_started(context, ticket_url(1))

    busy = await relay.prepare_ticket(2)

    assert busy.ok is False
    assert busy.status == "busy"
    assert context.pages_for(2) == []
    context.goto_gates[ticket_url(1)].set()
    assert (await slow).status == "prepared"


@pytest.mark.asyncio
async def test_ttl_expiry_closes_stale_tab(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(
        monkeypatch, tmp_path, zendesk_prewarm_ttl_seconds=60
    )
    await relay.prepare_ticket(101)
    await relay.prepare_ticket(102)
    stale = context.pages_for(101)[0]
    relay._prepared[101].touched_at -= 61

    closed = await relay.expire_prepared_tabs()

    assert closed == 1
    assert stale.closed is True
    assert relay.prepared_ticket_ids() == [102]
    assert context.close_count == 0


@pytest.mark.asyncio
async def test_janitor_expires_tabs_in_background():
    class Relay:
        def __init__(self):
            self.calls = 0
            self.called = asyncio.Event()

        async def expire_prepared_tabs(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient")
            self.called.set()
            return 1

    relay = Relay()
    task = asyncio.create_task(run_prepared_tab_janitor(relay, interval_seconds=0.01))
    await asyncio.wait_for(relay.called.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert relay.calls >= 2
    assert prewarm_cleanup_interval_seconds(180) == 30.0
    assert prewarm_cleanup_interval_seconds(15) == 5.0


@pytest.mark.asyncio
async def test_send_falls_back_when_prepared_page_expired(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    prepared_page = context.created[0]
    relay._prepared[101].touched_at -= 10_000

    result = await relay.send_message(SendRequest(ticket_id=101, body="hello"))

    assert result.status == "sent"
    assert prepared_page.closed is True
    assert prepared_page.sent == []
    assert len(context.pages_for(101)) == 2


@pytest.mark.asyncio
async def test_send_falls_back_when_prepared_page_closed(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    context.created[0].closed = True

    result = await relay.send_message(SendRequest(ticket_id=101, body="hello"))

    assert result.status == "sent"
    fresh_page = context.pages_for(101)[1]
    assert fresh_page.sent and "hello" in fresh_page.sent[0]
    assert context.close_count == 0


@pytest.mark.asyncio
async def test_send_falls_back_when_prepared_page_redirected_to_login(
    monkeypatch, tmp_path
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    prepared_page = context.created[0]
    prepared_page.url = f"{BASE}/auth/v2/login/signin?return_to=x"

    result = await relay.send_message(SendRequest(ticket_id=101, body="hello"))

    assert result.status == "sent"
    assert prepared_page.closed is True
    assert prepared_page.actions == []
    assert len(context.pages_for(101)) == 2


@pytest.mark.asyncio
async def test_send_falls_back_when_presend_stage_fails_on_prepared_page(
    monkeypatch, tmp_path, caplog
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    prepared_page = context.created[0]
    prepared_page.fail_fill = True

    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        result = await relay.send_message(SendRequest(ticket_id=101, body="hello"))

    assert result.ok is True
    assert result.status == "sent"
    assert prepared_page.sent == []
    assert ("click", SEND_BUTTON) not in prepared_page.actions
    assert prepared_page.closed is True
    fresh_page = context.pages_for(101)[1]
    assert fresh_page.sent and "hello" in fresh_page.sent[0]
    # Falling back to a fresh tab does not recycle the shared context.
    assert context.close_count == 0
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "prepared_fallback=TimeoutError:fill" in messages


@pytest.mark.asyncio
async def test_send_is_not_blocked_by_slow_prepare_for_another_ticket(
    monkeypatch, tmp_path
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    context.goto_gates[ticket_url(1)] = asyncio.Event()
    slow_prepare = asyncio.create_task(relay.prepare_ticket(1))
    await wait_started(context, ticket_url(1))

    result = await asyncio.wait_for(
        relay.send_message(SendRequest(ticket_id=2, body="hello")),
        timeout=1,
    )

    assert result.status == "sent"
    assert not slow_prepare.done()
    context.goto_gates[ticket_url(1)].set()
    prepared = await asyncio.wait_for(slow_prepare, timeout=2)
    assert prepared.status == "prepared"
    assert relay.prepared_ticket_ids() == [1]


@pytest.mark.asyncio
async def test_same_ticket_send_adopts_inflight_prepare_without_double_navigation(
    monkeypatch, tmp_path
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay._get_or_create_context()
    context.goto_gates[ticket_url(7)] = asyncio.Event()
    prepare = asyncio.create_task(relay.prepare_ticket(7))
    await wait_started(context, ticket_url(7))
    send = asyncio.create_task(relay.send_message(SendRequest(ticket_id=7, body="hi")))
    await asyncio.sleep(0.05)
    assert not send.done()

    context.goto_gates[ticket_url(7)].set()
    sent = await asyncio.wait_for(send, timeout=2)
    prepared = await asyncio.wait_for(prepare, timeout=2)

    assert prepared.status == "prepared"
    assert sent.status == "sent"
    pages = context.pages_for(7)
    assert len(pages) == 1
    assert pages[0].gotos == [ticket_url(7)]
    assert pages[0].closed is True
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_same_ticket_send_supersedes_a_hung_prepare(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    relay._PREPARE_ADOPT_TIMEOUT_SECONDS = 0.05
    await relay._get_or_create_context()
    context.goto_gates[ticket_url(7)] = asyncio.Event()
    prepare = asyncio.create_task(relay.prepare_ticket(7))
    await wait_started(context, ticket_url(7))
    hung_page = context.created[0]
    # The gate stays closed for the hung tab; the fresh tab navigates freely.
    original_goto = _Page.goto

    async def goto(page, url, *, wait_until=None):
        if page is not hung_page:
            context.goto_gates.pop(url, None)
        await original_goto(page, url, wait_until=wait_until)

    monkeypatch.setattr(_Page, "goto", goto)

    sent = await asyncio.wait_for(
        relay.send_message(SendRequest(ticket_id=7, body="hi")), timeout=2
    )
    prepared = await asyncio.wait_for(prepare, timeout=2)

    assert sent.status == "sent"
    assert prepared.ok is False
    assert prepared.status == "prepare_failed"
    assert prepared.error == "prepare_cancelled"
    assert hung_page.closed is True
    assert hung_page.actions == []
    assert relay.prepared_ticket_ids() == []
    assert context.close_count == 0


@pytest.mark.asyncio
async def test_release_closes_prepared_tab_and_is_idempotent(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(101)
    page = context.created[0]

    assert await relay.release_prepared(101) is True
    assert await relay.release_prepared(101) is False
    assert await relay.release_prepared(999) is False
    assert page.closed is True
    assert context.pages[0].closed is False
    assert context.close_count == 0


@pytest.mark.asyncio
async def test_release_cancels_inflight_prepare(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    context.goto_gates[ticket_url(101)] = asyncio.Event()
    prepare = asyncio.create_task(relay.prepare_ticket(101))
    await wait_started(context, ticket_url(101))
    page = context.created[0]

    released = await relay.release_prepared(101)
    result = await asyncio.wait_for(prepare, timeout=2)

    assert released is True
    assert result.status == "prepare_failed"
    assert result.error == "prepare_cancelled"
    assert page.closed is True
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_prepare_reports_login_required_without_auto_login(
    monkeypatch, tmp_path
):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    context.redirects[ticket_url(101)] = f"{BASE}/auth/v2/login/signin"

    result = await relay.prepare_ticket(101)

    assert result.ok is False
    assert result.status == "login_required"
    assert context.created[0].closed is True
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_prepare_failure_closes_tab(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    original_new_page = context.new_page

    async def new_page():
        page = await original_new_page()
        page.composer_missing = True
        return page

    context.new_page = new_page

    result = await relay.prepare_ticket(101)

    assert result.ok is False
    assert result.status == "prepare_failed"
    assert result.error.endswith(":composer")
    assert context.created[0].closed is True
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_context_recycle_closes_all_pooled_tabs(monkeypatch, tmp_path):
    relay, (first, second), manager = make_relay(monkeypatch, tmp_path, contexts=2)
    await relay.prepare_ticket(1)
    await relay.prepare_ticket(2)
    pooled = list(first.created)
    relay._context_uses = relay._RECYCLE_AFTER_USES

    result = await relay.send_message(SendRequest(ticket_id=3, body="hello"))

    assert result.status == "sent"
    assert first.close_count == 1
    assert all(page.closed for page in pooled)
    assert relay.prepared_ticket_ids() == []
    assert manager.chromium.launch_count == 2
    assert second.close_count == 0
    assert second.open_pages() == [second.pages[0]]


@pytest.mark.asyncio
async def test_shutdown_closes_pooled_and_inflight_tabs(monkeypatch, tmp_path):
    relay, (context,), manager = make_relay(monkeypatch, tmp_path)
    await relay.prepare_ticket(1)
    context.goto_gates[ticket_url(2)] = asyncio.Event()
    inflight = asyncio.create_task(relay.prepare_ticket(2))
    await wait_started(context, ticket_url(2))

    await relay.close()
    result = await asyncio.wait_for(inflight, timeout=2)

    assert result.error == "prepare_cancelled"
    assert all(page.closed for page in context.created)
    assert context.close_count == 1
    assert manager.stop_count == 1
    assert relay.prepared_ticket_ids() == []


@pytest.mark.asyncio
async def test_shutdown_waits_for_an_active_send(monkeypatch, tmp_path):
    relay, (context,), _ = make_relay(monkeypatch, tmp_path)
    context.goto_gates[ticket_url(5)] = asyncio.Event()
    send = asyncio.create_task(relay.send_message(SendRequest(ticket_id=5, body="x")))
    await wait_started(context, ticket_url(5))

    closing = asyncio.create_task(relay.close())
    await asyncio.sleep(0.05)
    assert not closing.done()
    assert context.close_count == 0

    context.goto_gates[ticket_url(5)].set()
    result = await asyncio.wait_for(send, timeout=2)
    await asyncio.wait_for(closing, timeout=2)

    assert result.status == "sent"
    assert context.close_count == 1


@pytest.mark.asyncio
async def test_ticket_url_matching_rejects_other_tickets_and_hosts(tmp_path):
    relay = ZendeskBrowserRelay(
        Settings(relay_api_key="x" * 32, zendesk_profile_dir=tmp_path)
    )

    assert relay._ticket_url_matches(ticket_url(12), 12)
    assert relay._ticket_url_matches(ticket_url(12) + "/events", 12)
    assert not relay._ticket_url_matches(ticket_url(123), 12)
    assert not relay._ticket_url_matches("https://evil.example/agent/tickets/12", 12)
    assert not relay._ticket_url_matches("about:blank", 12)

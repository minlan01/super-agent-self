"""Unit tests for the browser egress guard — fake context / route / request, no browser.

What these fakes stand in for was measured on Playwright 1.62 / Chromium 151
and is pinned by test_browser_egress_live.py: a redirect follow-up never
re-enters ``context.route()``, ws(s):// handshakes need ``route_web_socket()``,
``page.close()`` can stall, a SharedWorker's requests never reach the
context at all, and neither does a dedicated Worker's WebSocket — whose
fetches, unlike its WebSocket, are routed.
"""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from packages.executor.tools import browser_egress, browser_tools
from packages.executor.tools.base import ExecutionContext
from packages.executor.tools.browser_egress import (
    BrowserEgressGuard,
    EgressConfig,
    install,
    redact_url,
    server_addr_is_internal,
)
from packages.executor.tools.browser_tools import BrowserOpen

# An address literal: the resolver answers it without a network round trip.
PUBLIC_IP = "93.184.216.34"
PUBLIC_URL = f"http://{PUBLIC_IP}/"
PUBLIC_ADDR = {"ipAddress": PUBLIC_IP, "port": 80}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakePage:
    def __init__(self, close_delay: float = 0.0) -> None:
        self.close_delay = close_delay
        self.closed = False

    async def close(self) -> None:
        await asyncio.sleep(self.close_delay)
        self.closed = True


class FakeFrame:
    def __init__(self, page: FakePage, *, main_frame: bool = True) -> None:
        self.page = page
        self.parent_frame = None if main_frame else object()


class FakeRequest:
    def __init__(
        self,
        url: str,
        *,
        navigation: bool = False,
        main_frame: bool = True,
        frame_error: bool = False,
        page: Any = None,
        redirected_from: Any = None,
    ) -> None:
        self.url = url
        self.method = "GET"
        self.navigation = navigation
        self.main_frame = main_frame
        self.frame_error = frame_error
        self.page = page if page is not None else FakePage()
        self._redirected_from = redirected_from

    def is_navigation_request(self) -> bool:
        return self.navigation

    @property
    def redirected_from(self) -> Any:
        return self._redirected_from

    @property
    def frame(self) -> FakeFrame:
        if self.frame_error:
            raise RuntimeError("Service Worker requests are not handled by Page or Context")
        return FakeFrame(self.page, main_frame=self.main_frame)


class FakeRoute:
    def __init__(self, url: str, **request_kwargs: Any) -> None:
        self.request = FakeRequest(url, **request_kwargs)
        self.actions: list[str] = []

    async def abort(self, error_code: str | None = None) -> None:
        self.actions.append(f"abort:{error_code}")

    async def continue_(self) -> None:
        self.actions.append("continue")


class FakeWebSocket:
    def __init__(self, url: str) -> None:
        self.url = url
        self.actions: list[str] = []

    async def close(self, code: int | None = None, reason: str | None = None) -> None:
        self.actions.append(f"close:{code}")

    def connect_to_server(self) -> None:
        self.actions.append("connect")


class FakeResponse:
    def __init__(
        self,
        request: Any,
        addr: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.request = request
        self.url = request.url
        self.addr = addr
        self.error = error

    async def server_addr(self) -> Any:
        if self.error is not None:
            raise self.error
        return self.addr


class FakeContext:
    """Records what install() wires up, in call order."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.init_scripts: list[str] = []
        self.pages: list[FakePage] = []
        self.closed = False

    async def add_init_script(self, *, script: str | None = None) -> None:
        self.calls.append("add_init_script")
        self.init_scripts.append(script or "")

    async def route(self, pattern: str, handler: Any) -> None:
        self.calls.append(f"route {pattern}")

    async def route_web_socket(self, pattern: str, handler: Any) -> None:
        self.calls.append(f"route_web_socket {pattern}")

    def on(self, event: str, handler: Any) -> None:
        self.calls.append(f"on {event}")

    async def new_page(self) -> FakePage:
        self.calls.append("new_page")
        page = FakePage()
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []
        self.new_context_kwargs: dict[str, Any] | None = None

    async def new_context(self, **kwargs: Any) -> FakeContext:
        self.new_context_kwargs = kwargs
        context = FakeContext()
        self.contexts.append(context)
        return context


def make_guard(allow_loopback: bool = False) -> tuple[FakeContext, BrowserEgressGuard]:
    context = FakeContext()
    return context, BrowserEgressGuard(context, EgressConfig(allow_loopback=allow_loopback))


def _age_cache(guard: BrowserEgressGuard, seconds: float) -> None:
    """Pretend *seconds* have passed since every cached verdict was stored."""
    for key, (expires, safe, reason) in list(guard._cache.items()):
        guard._cache[key] = (expires - seconds, safe, reason)


@pytest.fixture
def resolver(monkeypatch):
    """Replaces socket.getaddrinfo; records every hostname it is asked for."""
    state = SimpleNamespace(calls=[], ips=[PUBLIC_IP], error=None)

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        state.calls.append(host)
        if state.error is not None:
            raise state.error
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in state.ips]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return state


def _write_app_yaml(root: Path, text: str) -> None:
    (root / "configs").mkdir(exist_ok=True)
    (root / "configs" / "app.yaml").write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# install(): every layer is wired onto the context
# ---------------------------------------------------------------------------


class TestInstall:
    async def test_wires_init_script_route_websocket_and_events(self):
        context = FakeContext()
        guard = await install(context, EgressConfig(allow_loopback=True))
        assert isinstance(guard, BrowserEgressGuard)
        assert context.calls == [
            "add_init_script",
            "route **/*",
            "route_web_socket **/*",
            "on request",
            "on response",
        ]
        assert context.init_scripts == [browser_egress.init_script(False)]
        assert guard.allow_loopback is True
        assert guard.allow_workers is False
        assert guard.tainted is False
        assert guard.taint_reason is None

    def test_config_defaults_to_strict(self):
        assert EgressConfig().allow_loopback is False
        assert EgressConfig().allow_workers is False


# ---------------------------------------------------------------------------
# context.route() handler
# ---------------------------------------------------------------------------


class TestRouteHandler:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:8765/",
        "http://localhost:8765/",
        "http://[::1]:8765/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/",
        "http://[fd00::1]/",
        "http://user@93.184.216.34/",
    ])
    async def test_unsafe_url_is_aborted(self, url):
        _context, guard = make_guard()
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"], url

    @pytest.mark.parametrize("url", [PUBLIC_URL, f"https://{PUBLIC_IP}:8443/x?a=1"])
    async def test_safe_url_continues(self, url):
        _context, guard = make_guard()
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["continue"], url

    @pytest.mark.parametrize("url", [
        "about:blank",
        "about:srcdoc",
        "data:text/html,<b>hi</b>",
        "blob:http://93.184.216.34/9f1c",
        "chrome-extension://abcdef/x.png",
        "chrome://settings/",
        "devtools://devtools/bundled/x.html",
    ])
    async def test_non_network_schemes_pass_without_consulting_the_guard(self, monkeypatch, url):
        def must_not_run(*args, **kwargs):
            raise AssertionError("the guard must not be consulted")

        monkeypatch.setattr(browser_egress, "validate_url_fast", must_not_run)
        monkeypatch.setattr(browser_egress, "validate_url", must_not_run)
        _context, guard = make_guard()
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["continue"], url

    @pytest.mark.parametrize("url", [
        "file:///C:/Windows/win.ini",
        "view-source:http://93.184.216.34/",
        "wyciwyg://0/http://93.184.216.34/",
    ])
    async def test_every_other_scheme_is_blocked(self, url):
        _context, guard = make_guard()
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"], url

    @pytest.mark.parametrize("url", [
        "ws://127.0.0.1:8765/ws",
        "wss://10.0.0.1/ws",
        "WS://localhost/ws",
    ])
    async def test_websocket_url_in_the_route_handler_is_judged_as_http(self, url):
        _context, guard = make_guard()
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"], url

    async def test_public_websocket_url_in_the_route_handler_continues(self):
        _context, guard = make_guard()
        route = FakeRoute(f"wss://{PUBLIC_IP}/ws")
        await guard.handle_route(route)
        assert route.actions == ["continue"]

    @pytest.mark.parametrize("url", ["http://127.0.0.1:8765/", "http://localhost:8765/"])
    async def test_loopback_passes_only_with_the_switch(self, url):
        _context, strict = make_guard()
        route = FakeRoute(url)
        await strict.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"], url

        _context, relaxed = make_guard(allow_loopback=True)
        route = FakeRoute(url)
        await relaxed.handle_route(route)
        assert route.actions == ["continue"], url

    @pytest.mark.parametrize("url", ["http://10.0.0.1/", "http://169.254.169.254/"])
    async def test_switch_does_not_open_the_other_internal_ranges(self, url):
        _context, guard = make_guard(allow_loopback=True)
        route = FakeRoute(url)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"], url

    async def test_blocked_main_frame_navigation_taints_the_context(self):
        _context, guard = make_guard()
        route = FakeRoute("http://10.0.0.1/admin?token=abc", navigation=True, main_frame=True)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]
        assert guard.tainted is True
        assert "10.0.0.1" in guard.taint_reason
        assert "token" not in guard.taint_reason

    @pytest.mark.parametrize("kwargs", [
        {"navigation": False},                              # sub-resource
        {"navigation": True, "main_frame": False},          # iframe
    ])
    async def test_blocked_subresource_or_iframe_does_not_taint(self, kwargs):
        _context, guard = make_guard()
        route = FakeRoute("http://10.0.0.1/x", **kwargs)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]
        assert guard.tainted is False

    async def test_blocked_navigation_of_unknown_frame_taints(self):
        _context, guard = make_guard()
        route = FakeRoute("http://10.0.0.1/x", navigation=True, frame_error=True)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]
        assert guard.tainted is True

    async def test_first_taint_wins(self):
        _context, guard = make_guard()
        await guard.handle_route(FakeRoute("http://10.0.0.1/a", navigation=True))
        await guard.handle_route(FakeRoute("http://192.168.1.1/b", navigation=True))
        assert "10.0.0.1" in guard.taint_reason

    @pytest.mark.parametrize("breaks", ["validate_url_fast", "validate_url"])
    async def test_handler_exception_still_aborts(self, monkeypatch, breaks):
        def boom(*args, **kwargs):
            raise RuntimeError("guard exploded")

        monkeypatch.setattr(browser_egress, breaks, boom)
        _context, guard = make_guard()
        route = FakeRoute(PUBLIC_URL)
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]

    async def test_failing_continue_does_not_crash_the_handler(self):
        class BrokenRoute(FakeRoute):
            async def continue_(self) -> None:
                raise RuntimeError("route is gone")

        _context, guard = make_guard()
        route = BrokenRoute("about:blank")
        await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]

    async def test_cancelled_handler_still_aborts(self, monkeypatch):
        # CancelledError is a BaseException: the except clause never sees it,
        # and Playwright holds the request until the route is told
        def cancelled(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(browser_egress, "validate_url_fast", cancelled)
        _context, guard = make_guard()
        route = FakeRoute(PUBLIC_URL)
        with pytest.raises(asyncio.CancelledError):
            await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]

    async def test_handler_still_aborts_when_logging_raises(self, monkeypatch):
        class BrokenLogger:
            def warning(self, *args, **kwargs):
                raise RuntimeError("logging is broken")

        class BrokenRoute(FakeRoute):
            async def continue_(self) -> None:
                raise RuntimeError("route is gone")

        monkeypatch.setattr(browser_egress, "logger", BrokenLogger())
        _context, guard = make_guard()
        route = BrokenRoute("about:blank")
        with pytest.raises(RuntimeError, match="logging is broken"):
            await guard.handle_route(route)
        assert route.actions == ["abort:blockedbyclient"]


# ---------------------------------------------------------------------------
# context.route_web_socket() handler
# ---------------------------------------------------------------------------


class TestWebSocketHandler:
    @pytest.mark.parametrize("url", [
        "ws://127.0.0.1/ws",
        "ws://localhost:8765/ws",
        "wss://10.0.0.1/ws",
        "wss://169.254.169.254/ws",
    ])
    async def test_unsafe_websocket_is_closed_without_connecting(self, url):
        _context, guard = make_guard()
        ws = FakeWebSocket(url)
        await guard.handle_web_socket(ws)
        assert ws.actions == ["close:1008"], url

    async def test_public_websocket_connects(self):
        _context, guard = make_guard()
        ws = FakeWebSocket(f"wss://{PUBLIC_IP}/ws")
        await guard.handle_web_socket(ws)
        assert ws.actions == ["connect"]

    async def test_loopback_websocket_passes_only_with_the_switch(self):
        _context, strict = make_guard()
        ws = FakeWebSocket("ws://127.0.0.1:8765/ws")
        await strict.handle_web_socket(ws)
        assert ws.actions == ["close:1008"]

        _context, relaxed = make_guard(allow_loopback=True)
        ws = FakeWebSocket("ws://127.0.0.1:8765/ws")
        await relaxed.handle_web_socket(ws)
        assert ws.actions == ["connect"]

    async def test_handler_exception_still_closes_the_socket(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("guard exploded")

        monkeypatch.setattr(browser_egress, "validate_url_fast", boom)
        _context, guard = make_guard()
        ws = FakeWebSocket(f"wss://{PUBLIC_IP}/ws")
        await guard.handle_web_socket(ws)
        assert ws.actions == ["close:1008"]

    async def test_cancelled_handler_still_closes_the_socket(self, monkeypatch):
        def cancelled(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(browser_egress, "validate_url_fast", cancelled)
        _context, guard = make_guard()
        ws = FakeWebSocket(f"wss://{PUBLIC_IP}/ws")
        with pytest.raises(asyncio.CancelledError):
            await guard.handle_web_socket(ws)
        assert ws.actions == ["close:1008"]

    async def test_handler_still_closes_the_socket_when_logging_raises(self, monkeypatch):
        class BrokenLogger:
            def warning(self, *args, **kwargs):
                raise RuntimeError("logging is broken")

        def boom(*args, **kwargs):
            raise RuntimeError("guard exploded")

        monkeypatch.setattr(browser_egress, "validate_url_fast", boom)
        monkeypatch.setattr(browser_egress, "logger", BrokenLogger())
        _context, guard = make_guard()
        ws = FakeWebSocket(f"wss://{PUBLIC_IP}/ws")
        with pytest.raises(RuntimeError, match="logging is broken"):
            await guard.handle_web_socket(ws)
        assert ws.actions == ["close:1008"]

    async def test_blocked_websocket_does_not_taint(self):
        _context, guard = make_guard()
        await guard.handle_web_socket(FakeWebSocket("ws://10.0.0.1/ws"))
        assert guard.tainted is False


# ---------------------------------------------------------------------------
# after the fact: request / response listeners
# ---------------------------------------------------------------------------


class TestRequestListener:
    @pytest.mark.parametrize("kwargs", [
        {"navigation": True, "main_frame": True},      # redirect hop of the main frame
        {"navigation": True, "main_frame": False},     # iframe navigation
    ])
    async def test_unsafe_navigation_taints_and_closes_the_page(self, kwargs):
        context, guard = make_guard()
        request = FakeRequest("http://10.0.0.1/x?secret=1", page=FakePage(), **kwargs)
        guard.on_request(request)
        assert await guard.settle() is True
        assert guard.tainted is True
        assert "10.0.0.1" in guard.taint_reason
        assert "secret" not in guard.taint_reason
        assert request.page.closed is True
        assert context.closed is False

    async def test_safe_navigation_is_left_alone(self):
        _context, guard = make_guard()
        request = FakeRequest(PUBLIC_URL, navigation=True, page=FakePage())
        guard.on_request(request)
        assert await guard.settle() is True
        assert guard.tainted is False
        assert request.page.closed is False

    async def test_subresource_requests_are_not_rechecked(self, monkeypatch):
        def must_not_run(*args, **kwargs):
            raise AssertionError("sub-resources were already checked before they were sent")

        monkeypatch.setattr(browser_egress, "validate_url_fast", must_not_run)
        _context, guard = make_guard()
        guard.on_request(FakeRequest("http://10.0.0.1/x", page=FakePage()))
        assert await guard.settle() is True
        assert guard.tainted is False

    async def test_subresource_redirect_hop_is_rechecked(self):
        # a script-driven request that followed a redirect is judged even
        # though it is no navigation: its request has already been sent
        context, guard = make_guard()
        request = FakeRequest(
            "http://10.0.0.1/x?secret=1",
            navigation=False,
            redirected_from=FakeRequest(PUBLIC_URL),
            page=FakePage(),
        )
        guard.on_request(request)
        assert await guard.settle() is True
        assert guard.tainted is True
        assert "redirect hop" in guard.taint_reason
        assert "10.0.0.1" in guard.taint_reason
        assert "secret" not in guard.taint_reason
        assert request.page.closed is True
        assert context.closed is False

    @pytest.mark.parametrize("url, tainted", [(PUBLIC_URL, False), ("http://10.0.0.1/x", True)])
    async def test_redirect_hop_whose_parent_cannot_be_read_is_rechecked(self, url, tainted):
        # redirected_from cannot be read (frame gone, ...) — the hop is judged
        # on its own URL rather than skipped
        class UnreadableParent(FakeRequest):
            @property
            def redirected_from(self) -> Any:
                raise RuntimeError("Service Worker requests are not handled by Page or Context")

        _context, guard = make_guard()
        checked: list[str] = []
        real_check = guard.check

        async def spy(target: str) -> tuple[bool, str]:
            checked.append(target)
            return await real_check(target)

        guard.check = spy
        request = UnreadableParent(url, page=FakePage())
        guard.on_request(request)

        assert await guard.settle() is True
        assert checked == [url]
        assert guard.tainted is tainted
        assert request.page.closed is tainted

    async def test_plain_subresource_with_a_safe_parent_is_left_alone(self):
        # a hop whose own target is public passes the re-check like a safe
        # navigation does
        _context, guard = make_guard()
        request = FakeRequest(
            PUBLIC_URL + "img",
            navigation=False,
            redirected_from=FakeRequest(PUBLIC_URL),
            page=FakePage(),
        )
        guard.on_request(request)
        assert await guard.settle() is True
        assert guard.tainted is False
        assert request.page.closed is False

    @pytest.mark.parametrize("url, tainted", [(PUBLIC_URL, False), ("http://10.0.0.1/x", True)])
    async def test_request_that_cannot_be_classified_is_rechecked(self, url, tainted):
        # skipping one would leave a request unjudged
        class UnclassifiableRequest(FakeRequest):
            def is_navigation_request(self) -> bool:
                raise RuntimeError("Service Worker requests are not handled by Page or Context")

        _context, guard = make_guard()
        checked: list[str] = []
        real_check = guard.check

        async def spy(target: str) -> tuple[bool, str]:
            checked.append(target)
            return await real_check(target)

        guard.check = spy
        request = UnclassifiableRequest(url, page=FakePage())
        guard.on_request(request)

        assert await guard.settle() is True
        assert checked == [url]
        assert guard.tainted is tainted
        assert request.page.closed is tainted

    async def test_page_of_unknown_frame_closes_every_page_of_the_context(self):
        context, guard = make_guard()
        context.pages = [FakePage(), FakePage()]
        request = FakeRequest("http://10.0.0.1/x", navigation=True, frame_error=True)
        guard.on_request(request)
        assert await guard.settle() is True
        assert guard.tainted is True
        assert [page.closed for page in context.pages] == [True, True]

    async def test_stalled_page_close_closes_the_context(self, monkeypatch):
        monkeypatch.setattr(browser_egress, "_PAGE_CLOSE_STALL", 0.05)
        context, guard = make_guard()
        page = FakePage(close_delay=60)
        guard.on_request(FakeRequest("http://10.0.0.1/x", navigation=True, page=page))
        assert await asyncio.wait_for(guard.settle(), 5) is True
        assert guard.tainted is True
        assert page.closed is False
        assert context.closed is True


class TestResponseListener:
    @pytest.mark.parametrize("addr", [
        {"ipAddress": "10.0.0.7", "port": 80},
        {"ipAddress": "127.0.0.1", "port": 8765},
        {"ipAddress": "::ffff:192.168.1.5", "port": 443},
        {"ipAddress": "169.254.169.254", "port": 80},
        {"ipAddress": "[fd00::1]", "port": 443},       # IPv6 peers come in brackets
        {"ipAddress": "[fe80::1%12]", "port": 80},     # ... a link-local one with its zone
        {"port": 80},                                   # no IP: cannot be judged
        "10.0.0.7",                                     # wrong shape: cannot be judged
    ])
    async def test_response_from_internal_address_taints_and_closes_the_page(self, addr):
        _context, guard = make_guard()
        response = FakeResponse(FakeRequest(PUBLIC_URL, page=FakePage()), addr=addr)
        guard.on_response(response)
        assert await guard.settle() is True
        assert guard.tainted is True
        assert response.request.page.closed is True

    async def test_taint_reason_names_the_address_not_the_query(self):
        _context, guard = make_guard()
        request = FakeRequest("http://93.184.216.34/x?token=abc", page=FakePage())
        guard.on_response(FakeResponse(request, addr={"ipAddress": "10.0.0.7", "port": 80}))
        assert await guard.settle() is True
        assert "10.0.0.7" in guard.taint_reason
        assert "token" not in guard.taint_reason

    @pytest.mark.parametrize("addr", [
        {"ipAddress": "93.184.216.34", "port": 80},
        {"ipAddress": "8.8.8.8", "port": 53},
        {"ipAddress": "[2606:4700:4700::1111]", "port": 443},   # a public IPv6 peer
        None,                                           # cache hit / fulfilled route
        {},
    ])
    async def test_response_from_public_or_unknown_address_is_accepted(self, addr):
        _context, guard = make_guard()
        page = FakePage()
        guard.on_response(FakeResponse(FakeRequest(PUBLIC_URL, page=page), addr=addr))
        assert await guard.settle() is True
        assert guard.tainted is False
        assert page.closed is False

    @pytest.mark.parametrize("addr, tainted", [
        ({"ipAddress": "127.0.0.1", "port": 8765}, False),
        ({"ipAddress": "::1", "port": 8765}, False),
        ({"ipAddress": "[::1]", "port": 8765}, False),
        ({"ipAddress": "10.0.0.7", "port": 80}, True),
        ({"ipAddress": "[fd00::1]", "port": 80}, True),
    ])
    async def test_switch_exempts_loopback_peers_only(self, addr, tainted):
        _context, guard = make_guard(allow_loopback=True)
        guard.on_response(FakeResponse(FakeRequest(PUBLIC_URL, page=FakePage()), addr=addr))
        assert await guard.settle() is True
        assert guard.tainted is tainted

    async def test_address_that_cannot_be_read_is_not_a_taint(self):
        _context, guard = make_guard()
        error = RuntimeError("Target page, context or browser has been closed")
        guard.on_response(FakeResponse(FakeRequest(PUBLIC_URL, page=FakePage()), error=error))
        assert await guard.settle() is True
        assert guard.tainted is False


class TestSettle:
    async def test_waits_for_a_check_spawned_while_waiting(self):
        # the browser reports another response while an earlier check is still
        # running: that one is awaited too — it is the one that finds the taint
        _context, guard = make_guard()
        page = FakePage()

        class SlowResponse(FakeResponse):
            async def server_addr(self) -> Any:
                await asyncio.sleep(0.05)             # a round trip to the browser
                return await super().server_addr()

        async def leads_to_another() -> None:
            request = FakeRequest(PUBLIC_URL + "img", page=page)
            guard.on_response(SlowResponse(request, addr={"ipAddress": "10.0.0.7", "port": 80}))

        guard._spawn(leads_to_another())
        assert await guard.settle() is True
        assert guard.tainted is True
        assert page.closed is True

    async def test_the_timeout_is_one_deadline_for_all_rounds(self, monkeypatch):
        timeouts: list[float | None] = []
        release = asyncio.Event()
        real_wait = asyncio.wait

        async def spy(tasks, timeout=None):
            timeouts.append(timeout)
            if len(timeouts) == 2:                  # the second round is under way
                release.set()
            return await real_wait(tasks, timeout=timeout)

        async def leads_to_another() -> None:
            # time.monotonic() ticks every 15.6 ms on Windows: let a tick pass
            # so the second round really is closer to the deadline
            await asyncio.sleep(0.05)
            guard._spawn(release.wait())

        monkeypatch.setattr(asyncio, "wait", spy)
        _context, guard = make_guard()
        guard._spawn(leads_to_another())

        assert await asyncio.wait_for(guard.settle(timeout=60), 5) is True
        # the next round only gets what is left of the timeout, never a new one
        assert len(timeouts) == 2
        assert timeouts[0] - 1 < timeouts[1] < timeouts[0] == 60

    async def test_returns_false_when_a_check_never_finishes(self):
        _context, guard = make_guard()
        guard._spawn(asyncio.Event().wait())
        assert await guard.settle(timeout=0.01) is False


class TestServerAddrIsInternal:
    @pytest.mark.parametrize("addr", [
        None,
        {},
        {"ipAddress": "93.184.216.34", "port": 80},
        {"ipAddress": "8.8.8.8"},
        {"ipAddress": "[2606:4700:4700::1111]", "port": 443},
        {"ipAddress": "[::ffff:8.8.8.8]", "port": 53},
    ])
    def test_public_or_missing_address(self, addr):
        assert server_addr_is_internal(addr) is False

    @pytest.mark.parametrize("addr", [
        {"port": 80},
        "10.0.0.7",
        {"ipAddress": ""},
        {"ipAddress": "10.0.0.7"},
        {"ipAddress": "127.0.0.1"},
        {"ipAddress": "nonsense"},
        {"ipAddress": "[fd00::1]"},
        {"ipAddress": "[::ffff:10.0.0.7]"},
        # brackets or zone removed, still not an address: internal
        {"ipAddress": "[]"},
        {"ipAddress": "[nonsense]"},
        {"ipAddress": "[2606:4700:4700::1111"},
        {"ipAddress": "2606:4700:4700::1111]"},
        {"ipAddress": "%"},
    ])
    def test_internal_or_unjudgeable_address(self, addr):
        assert server_addr_is_internal(addr) is True

    def test_switch_exempts_loopback_peer_only(self):
        assert server_addr_is_internal({"ipAddress": "127.0.0.1"}, allow_loopback=True) is False
        assert server_addr_is_internal({"ipAddress": "[::1]"}, allow_loopback=True) is False
        assert server_addr_is_internal({"ipAddress": "10.0.0.7"}, allow_loopback=True) is True
        assert server_addr_is_internal({"ipAddress": "[fd00::1]"}, allow_loopback=True) is True

    def test_bracketed_loopback_is_internal_without_the_switch(self):
        assert server_addr_is_internal({"ipAddress": "[::1]"}) is True


# ---------------------------------------------------------------------------
# verdict cache
# ---------------------------------------------------------------------------


class TestVerdictCache:
    async def test_hit_does_not_resolve_again(self, resolver):
        _context, guard = make_guard()
        assert await guard.check("https://site.example.org/a") == (True, "ok")
        assert await guard.check("http://site.example.org:8443/b?c=d") == (True, "ok")
        assert await guard.check("https://SITE.example.org.:8443/e") == (True, "ok")
        assert resolver.calls == ["site.example.org"]

    async def test_other_hosts_are_resolved_separately(self, resolver):
        _context, guard = make_guard()
        await guard.check("https://one.example.org/")
        await guard.check("https://two.example.org/")
        assert resolver.calls == ["one.example.org", "two.example.org"]

    async def test_safe_verdict_expires_after_30_seconds(self, resolver):
        _context, guard = make_guard()
        await guard.check("https://site.example.org/")
        _age_cache(guard, 29)
        assert await guard.check("https://site.example.org/") == (True, "ok")
        assert len(resolver.calls) == 1
        _age_cache(guard, 2)
        await guard.check("https://site.example.org/")
        assert len(resolver.calls) == 2

    async def test_blocked_dns_verdict_is_cached_for_300_seconds(self, resolver):
        resolver.ips = ["10.0.0.5"]
        _context, guard = make_guard()
        ok, reason = await guard.check("https://site.example.org/")
        assert ok is False
        assert "Resolved to private IP: 10.0.0.5" in reason
        _age_cache(guard, 299)
        assert await guard.check("https://site.example.org/") == (False, reason)
        assert len(resolver.calls) == 1
        _age_cache(guard, 2)
        await guard.check("https://site.example.org/")
        assert len(resolver.calls) == 2

    async def test_dns_failure_is_retried_after_5_seconds(self, resolver):
        resolver.error = socket.gaierror("name or service not known")
        _context, guard = make_guard()
        ok, reason = await guard.check("https://site.example.org/")
        assert ok is False
        assert reason.startswith("DNS resolution failed")
        _age_cache(guard, 4)
        await guard.check("https://site.example.org/")
        assert len(resolver.calls) == 1
        _age_cache(guard, 2)
        resolver.error = None                        # the name came back
        assert await guard.check("https://site.example.org/") == (True, "ok")
        assert len(resolver.calls) == 2

    async def test_blocked_literal_never_reaches_the_resolver(self, resolver):
        _context, guard = make_guard()
        assert (await guard.check("http://127.0.0.1:8765/"))[0] is False
        assert (await guard.check("http://127.0.0.1:8765/"))[0] is False
        assert (await guard.check("http://localhost:8765/"))[0] is False
        assert resolver.calls == []

    async def test_verdicts_follow_the_switch(self, resolver):
        resolver.ips = ["127.0.0.1"]
        _context, strict = make_guard()
        assert (await strict.check("https://site.example.org/"))[0] is False
        _context, relaxed = make_guard(allow_loopback=True)
        assert await relaxed.check("https://site.example.org/") == (True, "ok")

    async def test_cache_is_bounded(self, resolver, monkeypatch):
        monkeypatch.setattr(browser_egress, "_CACHE_MAX", 8)
        _context, guard = make_guard()
        for i in range(10):
            await guard.check(f"http://host{i}.example.org/")
        assert len(guard._cache) == 8
        assert "host0.example.org" not in guard._cache
        assert "host1.example.org" not in guard._cache
        assert "host9.example.org" in guard._cache

    async def test_idn_hostnames_are_never_cached(self, monkeypatch):
        # Unicode case folding is not one-to-one: two spellings of a name
        # could share a lowercase key while resolving differently
        pytest.importorskip("idna")                  # httpx's encoder, used by the guard
        url = "https://f\u00e4\u00df.de/"
        calls = []

        def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            calls.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        _context, guard = make_guard()
        assert await guard.check(url) == (True, "ok")
        assert await guard.check(url) == (True, "ok")
        assert len(calls) == 2                         # resolved again: no cache entry
        assert all(host.startswith("xn--") for host in calls)
        assert guard._cache == {}

    async def test_check_never_raises(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("guard exploded")

        monkeypatch.setattr(browser_egress, "validate_url_fast", boom)
        _context, guard = make_guard()
        ok, reason = await guard.check(PUBLIC_URL)
        assert ok is False
        assert "egress check failed" in reason


class TestRedactUrl:
    @pytest.mark.parametrize("url, expected", [
        ("http://93.184.216.34/x?a=1#frag", "http://93.184.216.34/x"),
        ("http://user:pw@10.0.0.1:8765/x?token=abc", "http://10.0.0.1:8765/x"),
        ("http://[::1]:8765/x?token=abc", "http://::1:8765/x"),
        ("about:blank", "about:blank"),
        ("data:text/html,hi", "data:text/html,hi"),
    ])
    def test_query_fragment_and_userinfo_are_dropped(self, url, expected):
        assert redact_url(url) == expected

    def test_unparseable_url(self):
        assert redact_url("http://[::1") == "<unparseable url>"


# ---------------------------------------------------------------------------
# browser_tools: switch + _get_page wiring
# ---------------------------------------------------------------------------


class TestAllowLoopbackSwitch:
    def test_missing_file_means_off(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_loopback() is False

    def test_true_means_on(self, monkeypatch, tmp_path):
        _write_app_yaml(tmp_path, "browser:\n  allow_loopback: true\n")
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_loopback() is True

    @pytest.mark.parametrize("text", [
        "browser:\n  headless: true\n",            # key missing
        "browser:\n  allow_loopback: false\n",
        'browser:\n  allow_loopback: "true"\n',    # only a real boolean counts
        "browser:\n  allow_loopback: 1\n",
        "browser: yes\n",                          # wrong shape
        "browser: {allow_loopback: true\n",        # broken YAML
    ])
    def test_anything_but_true_means_off(self, monkeypatch, tmp_path, text):
        _write_app_yaml(tmp_path, text)
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_loopback() is False

    def test_is_url_safe_passes_the_switch_through(self):
        ok, reason = browser_tools._is_url_safe("http://127.0.0.1:8765/", False)
        assert ok is False
        assert reason.startswith("Blocked hostname: 127.0.0.1")
        assert browser_tools._is_url_safe("http://127.0.0.1:8765/", True) == (True, "ok")

    def test_is_url_safe_defaults_to_strict(self):
        assert browser_tools._is_url_safe("http://127.0.0.1:8765/")[0] is False
        assert browser_tools._is_url_safe(PUBLIC_URL) == (True, "ok")


class TestAllowWorkersSwitch:
    def test_missing_file_means_off(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_workers() is False

    def test_true_means_on(self, monkeypatch, tmp_path):
        _write_app_yaml(tmp_path, "browser:\n  allow_workers: true\n")
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_workers() is True

    @pytest.mark.parametrize("text", [
        "browser:\n  allow_loopback: true\n",     # the other switch is not this one
        "browser:\n  allow_workers: false\n",
        'browser:\n  allow_workers: "true"\n',    # only a real boolean counts
        "browser:\n  allow_workers: 1\n",
        "browser: yes\n",                         # wrong shape
        "browser: {allow_workers: true\n",        # broken YAML
    ])
    def test_anything_but_true_means_off(self, monkeypatch, tmp_path, text):
        _write_app_yaml(tmp_path, text)
        monkeypatch.chdir(tmp_path)
        assert browser_tools._load_allow_workers() is False


class TestGetPage:
    async def test_new_context_is_guarded_before_its_first_page(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)                 # no configs/app.yaml: switch off
        browser = FakeBrowser()
        monkeypatch.setattr(browser_tools, "_browser", browser)

        ec = ExecutionContext(task_id="t1", step_id="s1")
        page = await browser_tools._get_page(ec)

        assert browser.new_context_kwargs == {"service_workers": "block"}
        context = browser.contexts[0]
        # the init script comes before new_page: it only reaches pages created
        # after it was registered
        assert context.calls == [
            "add_init_script",
            "route **/*",
            "route_web_socket **/*",
            "on request",
            "on response",
            "new_page",
        ]
        assert page is context.pages[0]
        assert ec._browser_context is context
        assert isinstance(ec._browser_egress, BrowserEgressGuard)
        assert ec._browser_egress.allow_loopback is False
        assert ec._browser_egress.allow_workers is False
        assert ec._browser_egress.tainted is False
        assert context.init_scripts == [browser_egress.init_script(False)]

    async def test_switch_is_read_when_the_context_is_created(self, monkeypatch, tmp_path):
        _write_app_yaml(tmp_path, "browser:\n  allow_loopback: true\n")
        monkeypatch.chdir(tmp_path)
        browser = FakeBrowser()
        monkeypatch.setattr(browser_tools, "_browser", browser)

        ec = ExecutionContext(task_id="t1", step_id="s1")
        await browser_tools._get_page(ec)
        assert ec._browser_egress.allow_loopback is True
        assert ec._browser_egress.allow_workers is False

    async def test_workers_switch_is_read_when_the_context_is_created(self, monkeypatch, tmp_path):
        _write_app_yaml(tmp_path, "browser:\n  allow_workers: true\n")
        monkeypatch.chdir(tmp_path)
        browser = FakeBrowser()
        monkeypatch.setattr(browser_tools, "_browser", browser)

        ec = ExecutionContext(task_id="t1", step_id="s1")
        await browser_tools._get_page(ec)
        assert ec._browser_egress.allow_workers is True
        assert ec._browser_egress.allow_loopback is False
        assert browser.contexts[0].init_scripts == [browser_egress.init_script(True)]

    async def test_a_context_without_a_guard_is_closed(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        browser = FakeBrowser()
        monkeypatch.setattr(browser_tools, "_browser", browser)

        async def failing_install(context: FakeContext, cfg: EgressConfig) -> None:
            raise AttributeError("route_web_socket")

        monkeypatch.setattr(browser_tools, "install", failing_install)
        ec = ExecutionContext(task_id="t1", step_id="s1")

        with pytest.raises(AttributeError):
            await browser_tools._get_page(ec)

        assert browser.contexts[0].closed is True        # no unguarded context left behind
        assert ec._browser_context is None
        assert ec._browser_egress is None

    async def test_existing_context_is_reused_without_a_new_guard(self, monkeypatch):
        browser = FakeBrowser()
        monkeypatch.setattr(browser_tools, "_browser", browser)
        context = FakeContext()
        guard = BrowserEgressGuard(context, EgressConfig())
        ec = ExecutionContext(
            task_id="t1", step_id="s1", _browser_context=context, _browser_egress=guard
        )

        page = await browser_tools._get_page(ec)

        assert page is context.pages[0]
        assert browser.contexts == []
        assert context.calls == ["new_page"]
        assert ec._browser_egress is guard

    def test_execution_context_default_has_no_guard(self):
        ec = ExecutionContext(task_id="t1", step_id="s1")
        assert ec._browser_egress is None
        assert "_browser_egress" not in repr(ec)


# ---------------------------------------------------------------------------
# browser.open: what it does with the guard's verdict
# ---------------------------------------------------------------------------


class FakeNavPage:
    """What browser.open needs from a page: goto / title / screenshot / close."""

    def __init__(
        self,
        *,
        final_url: str | None = None,
        addr: Any = None,
        addr_error: Exception | None = None,
        goto_error: Exception | None = None,
        screenshot_error: Exception | None = None,
    ) -> None:
        self.url = "about:blank"
        self.final_url = final_url
        self.addr = addr
        self.addr_error = addr_error
        self.goto_error = goto_error
        self.screenshot_error = screenshot_error
        self.on_goto: Any = None
        self.on_screenshot: Any = None
        self.screenshot_path: str | None = None
        self.closed = False

    async def _hook(self, name: str) -> None:
        hook = getattr(self, name)
        if hook is None:
            return
        result = hook()
        if asyncio.iscoroutine(result):
            await result

    async def goto(
        self, url: str, timeout: int | None = None, wait_until: str | None = None
    ) -> Any:
        await self._hook("on_goto")
        if self.goto_error is not None:
            raise self.goto_error
        self.url = self.final_url or url
        if self.url == "about:blank":
            return None
        request = FakeRequest(self.url, navigation=True, page=self)
        return FakeResponse(request, addr=self.addr, error=self.addr_error)

    async def title(self) -> str:
        return "a title"

    async def screenshot(self, path: str = None, **kwargs: Any) -> None:
        await self._hook("on_screenshot")
        if self.screenshot_error is not None:
            raise self.screenshot_error
        self.screenshot_path = path
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

    async def close(self) -> None:
        self.closed = True


def _wire(monkeypatch, page: FakeNavPage, *, allow_loopback: bool = False) -> BrowserEgressGuard:
    """browser.open runs against *page*; returns the guard its context carries."""
    context = FakeContext()
    guard = BrowserEgressGuard(context, EgressConfig(allow_loopback=allow_loopback))

    async def fake_get_page(ec: ExecutionContext) -> FakeNavPage:
        ec._browser_context = context
        ec._browser_egress = guard
        return page

    monkeypatch.setattr(browser_tools, "_get_page", fake_get_page)
    monkeypatch.setattr(browser_tools, "_load_allow_loopback", lambda: allow_loopback)
    return guard


def _screenshots(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "screenshots").glob("*.png"))


async def _open(url: str, tmp_path: Path) -> Any:
    ec = ExecutionContext(task_id="t1", step_id="s1", workspace_root=str(tmp_path))
    return await BrowserOpen().execute({"url": url}, ec)


class TestBrowserOpenVerdict:
    async def test_clean_page_is_shown(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr=PUBLIC_ADDR)
        _wire(monkeypatch, page)

        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is True
        assert len(result.artifacts) == 1
        assert _screenshots(tmp_path) == [Path(result.artifacts[0]).name]
        assert page.closed is False

    async def test_about_blank_still_opens(self, monkeypatch, tmp_path):
        page = FakeNavPage()
        _wire(monkeypatch, page)

        result = await _open("about:blank", tmp_path)

        assert result.success is True
        assert result.output["title"] == "a title"

    @pytest.mark.parametrize("url", ["http://127.0.0.1:8765/", "http://10.0.0.1/"])
    async def test_unsafe_url_is_refused_before_any_page_exists(self, monkeypatch, tmp_path, url):
        page = FakeNavPage()
        _wire(monkeypatch, page)

        result = await _open(url, tmp_path)

        assert result.success is False
        assert "egress" not in result.error.lower()
        assert page.screenshot_path is None
        assert _screenshots(tmp_path) == []

    async def test_loopback_url_needs_the_switch(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr={"ipAddress": "127.0.0.1", "port": 8765})
        _wire(monkeypatch, page, allow_loopback=True)

        result = await _open("http://127.0.0.1:8765/", tmp_path)

        assert result.success is True
        assert result.artifacts

    async def test_taint_while_loading_fails_closed_when_goto_raises(self, monkeypatch, tmp_path):
        # a redirect hop: the guard's request layer flags it and closes the
        # page, which is what makes goto raise
        closed = RuntimeError("Target page, context or browser has been closed")
        page = FakeNavPage(goto_error=closed, addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        async def redirect_hop() -> None:
            guard.on_request(FakeRequest("http://10.0.0.1/x?secret=1", navigation=True, page=page))
            await asyncio.sleep(0)

        page.on_goto = redirect_hop
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error.startswith("Blocked by egress guard: navigation to http://10.0.0.1/x")
        assert "secret" not in result.error
        assert page.closed is True
        assert page.screenshot_path is None
        assert _screenshots(tmp_path) == []

    async def test_taint_while_loading_fails_closed_when_goto_returns(self, monkeypatch, tmp_path):
        # a response served by an internal peer, seen by the guard's response layer
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        async def internal_subresource() -> None:
            request = FakeRequest(PUBLIC_URL + "img", page=page)
            guard.on_response(FakeResponse(request, addr={"ipAddress": "10.0.0.7", "port": 80}))
            await asyncio.sleep(0)

        page.on_goto = internal_subresource
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: response of http://93.184.216.34/img "
            "served by internal address 10.0.0.7"
        )
        assert page.closed is True
        assert _screenshots(tmp_path) == []

    async def test_landing_on_an_unsafe_url_fails_closed(self, monkeypatch, tmp_path):
        # the page ended up somewhere no guard layer saw a request for
        page = FakeNavPage(
            final_url="http://10.0.0.1/admin?token=abc",
            addr={"ipAddress": "10.0.0.1", "port": 80},
        )
        _wire(monkeypatch, page)

        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error.startswith(
            "Blocked by egress guard: landed on http://10.0.0.1/admin: Blocked hostname: 10.0.0.1"
        )
        assert "token" not in result.error
        assert page.closed is True
        assert _screenshots(tmp_path) == []

    async def test_main_document_from_internal_address_fails_closed(self, monkeypatch, tmp_path):
        # a name that resolved internally for the browser, publicly for the guard
        page = FakeNavPage(addr={"ipAddress": "10.0.0.7", "port": 80})
        _wire(monkeypatch, page)

        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: main document served by an internal address"
        )
        assert page.closed is True
        assert _screenshots(tmp_path) == []

    async def test_loopback_peer_passes_with_the_switch(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr={"ipAddress": "127.0.0.1", "port": 8765})
        _wire(monkeypatch, page, allow_loopback=True)

        result = await _open("http://127.0.0.1:8765/", tmp_path)

        assert result.success is True

    async def test_unreadable_main_document_address_fails_closed(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr_error=RuntimeError("Target closed"))
        _wire(monkeypatch, page)

        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: main document address unavailable (RuntimeError)"
        )
        assert page.closed is True
        assert _screenshots(tmp_path) == []

    async def test_unrelated_errors_keep_their_message(self, monkeypatch, tmp_path):
        page = FakeNavPage(goto_error=RuntimeError("net::ERR_NAME_NOT_RESOLVED"), addr=PUBLIC_ADDR)
        _wire(monkeypatch, page)

        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == "net::ERR_NAME_NOT_RESOLVED"
        assert page.closed is False

    async def test_taint_during_the_screenshot_is_reported(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        def late_taint() -> None:
            guard._taint("response of http://x/y served by internal address 10.0.0.7")
            raise RuntimeError("Target page, context or browser has been closed")

        page.on_screenshot = late_taint
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: response of http://x/y served by internal address 10.0.0.7"
        )
        assert page.closed is True
        assert _screenshots(tmp_path) == []

    async def test_taint_right_after_the_screenshot_removes_it(self, monkeypatch, tmp_path):
        # the guard flags the context after the picture was taken
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        def late_taint() -> None:
            guard._taint("response of http://x/y served by internal address 10.0.0.7")

        page.on_screenshot = late_taint
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: response of http://x/y served by internal address 10.0.0.7"
        )
        assert page.screenshot_path is not None             # the picture was taken ...
        assert _screenshots(tmp_path) == []                 # ... and is not left behind
        assert page.closed is True

    async def test_response_seen_during_the_screenshot_is_awaited(self, monkeypatch, tmp_path):
        # an internal answer that arrives while the screenshot is taken: the
        # guard's response layer has only started when the picture is on disk
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        def internal_answer() -> None:
            request = FakeRequest(PUBLIC_URL + "late.png", page=page)
            guard.on_response(FakeResponse(request, addr={"ipAddress": "10.0.0.7", "port": 80}))

        page.on_screenshot = internal_answer
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == (
            "Blocked by egress guard: response of http://93.184.216.34/late.png "
            "served by internal address 10.0.0.7"
        )
        assert page.screenshot_path is not None
        assert _screenshots(tmp_path) == []
        assert page.closed is True

    async def test_checks_that_do_not_settle_after_the_screenshot_fail_closed(
        self, monkeypatch, tmp_path
    ):
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)
        rounds: list[float] = []

        async def second_round_never_ends(timeout: float = 2.0) -> bool:
            rounds.append(timeout)
            return len(rounds) < 2

        guard.settle = second_round_never_ends
        result = await _open(PUBLIC_URL, tmp_path)

        assert rounds == [2.0, 2.0]
        assert result.success is False
        assert result.error == "Blocked by egress guard: egress checks did not settle"
        assert page.screenshot_path is not None
        assert _screenshots(tmp_path) == []
        assert page.closed is True

    async def test_screenshot_that_cannot_be_deleted_is_emptied(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        def late_taint() -> None:
            guard._taint("response of http://x/y served by internal address 10.0.0.7")

        def locked(self: Path, *args: Any, **kwargs: Any) -> None:
            raise PermissionError("file is locked")

        page.on_screenshot = late_taint
        monkeypatch.setattr(Path, "unlink", locked)
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        [leftover] = _screenshots(tmp_path)
        assert leftover == Path(page.screenshot_path).name
        assert (tmp_path / "screenshots" / leftover).read_bytes() == b""
        assert page.closed is True

    async def test_checks_that_do_not_settle_fail_closed(self, monkeypatch, tmp_path):
        page = FakeNavPage(addr=PUBLIC_ADDR)
        guard = _wire(monkeypatch, page)

        async def never_settles(timeout: float = 2.0) -> bool:
            return False

        guard.settle = never_settles
        result = await _open(PUBLIC_URL, tmp_path)

        assert result.success is False
        assert result.error == "Blocked by egress guard: egress checks did not settle"
        assert _screenshots(tmp_path) == []


# ---------------------------------------------------------------------------
# Workers: no layer sees a SharedWorker, none the WebSocket of a dedicated
# Worker, so install() takes them away from every page unless allowed
# ---------------------------------------------------------------------------


def _constructor_outcome(script: str, ctor: str) -> str:
    """Run *script* in node, then ``new <ctor>('/w.js')``: ``created``,
    ``threw <error>``, or empty when the probe did not get that far. A
    stand-in constructor is defined first — node has no Worker of its own —
    so it is created unless *script* stops it."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    probe = subprocess.run(
        [node, "-"],
        input=(
            f"globalThis.{ctor} = class {{ constructor(url) {{ this.url = url; }} }};\n"
            f"{script}\n"
            f"try {{ new {ctor}('/w.js'); console.log('created'); }}\n"
            "catch (e) { console.log('threw ' + e.name + ': ' + e.message); }\n"
        ),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return probe.stdout.strip()


class TestWorkerBlock:
    async def test_init_script_makes_new_shared_worker_and_new_worker_throw(self):
        context = FakeContext()
        await install(context, EgressConfig())
        [script] = context.init_scripts
        assert script == browser_egress.init_script(False)

        assert _constructor_outcome("", "SharedWorker") == "created"   # the probes work
        assert _constructor_outcome("", "Worker") == "created"
        assert _constructor_outcome(script, "SharedWorker") == (
            "threw TypeError: SharedWorker is not a constructor"
        )
        assert _constructor_outcome(script, "Worker") == (
            "threw TypeError: Worker is not a constructor"
        )

    async def test_switch_leaves_the_worker_to_the_page(self):
        context = FakeContext()
        await install(context, EgressConfig(allow_workers=True))
        [script] = context.init_scripts
        assert script == browser_egress.init_script(True)

        assert _constructor_outcome(script, "SharedWorker") == (
            "threw TypeError: SharedWorker is not a constructor"
        )
        assert _constructor_outcome(script, "Worker") == "created"

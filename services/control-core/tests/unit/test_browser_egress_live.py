"""Real-browser tests for the browser egress guard (headless Chromium via Playwright).

Each test starts its own Chromium against a throw-away HTTP server on
127.0.0.1 and goes through ``_get_page`` — the path browser.open takes.
Skipped when Playwright or its Chromium build is not installed.

What is pinned here, and why it matters (measured on Playwright 1.62 /
Chromium 151):

* a redirect follow-up never re-enters ``context.route()``: a 302 to an
  internal address is caught after the fact — the request has been sent,
  the page is closed and browser.open refuses to show it;
* sub-resources to internal targets never leave the browser;
* ws:// handshakes are intercepted by ``route_web_socket()`` only;
* loopback needs ``browser.allow_loopback: true`` and opens nothing else —
  over IPv6 too, where Chromium reports the peer as ``[::1]``;
* a page cannot create a SharedWorker — its traffic is invisible to every
  layer, so the guard's init script makes ``new SharedWorker()`` throw and
  the worker script is never fetched. The same goes for a dedicated Worker
  unless ``browser.allow_workers: true``: its fetches are routed, but a
  WebSocket opened inside it is seen by no layer at all.

Internal targets are spelled 192.0.2.1 (TEST-NET-1, RFC 5737): the guard
blocks them like any other internal address, and no network delivers them
to a real host — which matters for the redirect follow-up, which the
browser really sends.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from packages.executor.tools import browser_egress, browser_tools
from packages.executor.tools.base import ExecutionContext
from packages.executor.tools.browser_egress import BrowserEgressGuard
from packages.executor.tools.browser_tools import PLAYWRIGHT_AVAILABLE, BrowserOpen, _get_page

try:
    from playwright.async_api import Page, Response, async_playwright
except ImportError:  # pragma: no cover - same degrade as the tools
    async_playwright = None

pytestmark = pytest.mark.unit

# 1x1 transparent PNG
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
# 1x1 opaque red PNG: what an internal target answers in the screenshot test
_RED_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9"
    "HQAAAABJRU5ErkJggg=="
)
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ---------------------------------------------------------------------------
# throw-away local server
# ---------------------------------------------------------------------------


class LocalServer:
    """HTTP server on 127.0.0.1 — on ``[::1]`` with ``bind="::1"``;
    ``hits`` records every request path."""

    def __init__(self, bind: str = "127.0.0.1") -> None:
        self.bind = bind
        self.hits: list[str] = []
        self.ws_handshakes = 0
        self.port = 0
        self._httpd: ThreadingHTTPServer | None = None

    def start(self) -> None:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def _send(
                self,
                body: str | bytes,
                content_type: str = "text/html; charset=utf-8",
                status: int = 200,
                headers: dict[str, str] | None = None,
            ) -> None:
                data = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                server.hits.append(self.path)
                path = self.path.split("?")[0]
                if path == "/redir":
                    # this follow-up is not routed: the browser sends it for real
                    self._send("", status=302, headers={"Location": "http://192.0.2.1/x"})
                elif path == "/js-nav":
                    self._send(
                        "<html><body>leaving"
                        "<script>location.href = 'http://10.0.0.1/x';</script></body></html>"
                    )
                elif path == "/page":
                    self._send(
                        "<html><body>"
                        '<img src="http://192.0.2.1/x">'
                        '<img src="http://10.0.0.1/x">'
                        f'<img src="http://127.0.0.1:{server.port}/ok.png">'
                        "</body></html>"
                    )
                elif path == "/ok.png":
                    self._send(_PNG, content_type="image/png")
                elif path == "/ws-page":
                    self._send(
                        "<html><body><script>"
                        f"new WebSocket('ws://127.0.0.1:{server.port}/ws');"
                        "</script></body></html>"
                    )
                elif path == "/ws":
                    self._websocket()
                elif path == "/shared-worker":
                    self._send(
                        "<html><body><script>new SharedWorker('/sw.js');</script></body></html>"
                    )
                elif path == "/sw.js":
                    self._send("onconnect = () => {};", content_type="text/javascript")
                elif path == "/worker":
                    self._send(
                        "<html><body><script>"
                        "window.__messages = []; window.__threw = null;\n"
                        "try {\n"
                        "  const w = new Worker('/w.js'); window.__worker = w;\n"
                        "  w.onmessage = (e) => window.__messages.push(e.data);\n"
                        "  w.onerror = (e) => window.__messages.push('worker error: '"
                        " + e.message);\n"
                        "} catch (err) { window.__threw = err.name + ': ' + err.message; }\n"
                        "</script></body></html>"
                    )
                elif path == "/w.js":
                    self._send(
                        "onmessage = (e) => {\n"
                        "  if (e.data === 'fetch') {\n"
                        "    fetch('http://192.0.2.1/worker-fetch')\n"
                        "      .then((r) => postMessage('fetch ok ' + r.status),\n"
                        "            (err) => postMessage('fetch failed ' + err.name));\n"
                        "  }\n"
                        f"  if (e.data === 'ws') {{\n"
                        f"    new WebSocket('ws://127.0.0.1:{server.port}/ws');\n"
                        "  }\n"
                        "};\n"
                        "postMessage('started');\n",
                        content_type="text/javascript",
                    )
                elif path == "/late":
                    # the image is only asked for once the screenshot is under way
                    self._send(
                        "<html><body style='margin:0'><h1>public page</h1>"
                        '<img id="late" width="320" height="200"></body></html>'
                    )
                elif path == "/fetch-hop":
                    # a page script's fetch() that 302s to another local
                    # server — the follow-up is not routed either
                    port = parse_qs(urlsplit(self.path).query).get("to", ["0"])[0]
                    self._send(
                        "<html><head><title>local</title></head><body><script>"
                        f"fetch('/hop?to={port}');"
                        "</script></body></html>"
                    )
                elif path == "/hop":
                    # this follow-up is not routed either: the browser sends it for real
                    port = parse_qs(urlsplit(self.path).query).get("to", ["0"])[0]
                    self._send(
                        "",
                        status=302,
                        headers={
                            "Location": f"http://127.0.0.1:{port}/secret.png",
                            "Cache-Control": "no-store",
                        },
                    )
                elif path == "/secret.png":
                    self._send(_RED_PNG, content_type="image/png")
                else:
                    self._send("<html><head><title>local</title></head><body>ok</body></html>")

            def _websocket(self) -> None:
                server.ws_handshakes += 1
                key = self.headers.get("Sec-WebSocket-Key", "")
                digest = hashlib.sha1((key + _WS_GUID).encode()).digest()
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", base64.b64encode(digest).decode())
                self.end_headers()
                self.close_connection = True

        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in self.bind else socket.AF_INET

        self._httpd = Server((self.bind, 0), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        self.port = self._httpd.server_address[1]

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()

    @property
    def base(self) -> str:
        host = f"[{self.bind}]" if ":" in self.bind else self.bind
        return f"http://{host}:{self.port}"


@pytest.fixture
def local_server():
    server = LocalServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def local_server_v6():
    """The same server on the IPv6 loopback; skipped where there is none."""
    server = LocalServer(bind="::1")
    try:
        server.start()
    except OSError as exc:
        pytest.skip(f"IPv6 loopback is not available: {exc}")
    yield server
    server.stop()


# ---------------------------------------------------------------------------
# fixtures: Chromium of this test's loop, and the switch read from the cwd
# ---------------------------------------------------------------------------


class _LiveBrowser:
    """Chromium owned by one test, plus the browser contexts it opened."""

    def __init__(self, playwright, browser) -> None:
        self.playwright = playwright
        self.browser = browser
        self.contexts: list = []


def _require_playwright() -> None:
    if not PLAYWRIGHT_AVAILABLE or async_playwright is None:
        pytest.skip("Playwright not installed")


@pytest.fixture
async def live_browser(monkeypatch):
    """A Chromium started on this test's own event loop.

    ``browser_tools`` keeps one global browser, bound to whichever loop
    started it; pytest-asyncio gives every test a fresh loop, so the global
    cannot be shared between tests.  The test's browser is injected in its
    place and everything it opened is closed on the same loop.
    """
    _require_playwright()
    try:
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # browser build missing, sandbox, ...
        pytest.skip(f"Chromium is not available: {exc}")
    monkeypatch.setattr(browser_tools, "_browser", browser)
    live = _LiveBrowser(playwright, browser)
    yield live
    while live.contexts:
        with contextlib.suppress(Exception):
            await live.contexts.pop().close()
    with contextlib.suppress(Exception):
        await browser.close()
    with contextlib.suppress(Exception):
        await playwright.stop()


@pytest.fixture
def loopback_off(monkeypatch, tmp_path):
    """No configs/app.yaml under the cwd — the switch is off."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def loopback_on(monkeypatch, tmp_path):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "app.yaml").write_text(
        "browser:\n  allow_loopback: true\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def workers_on(monkeypatch, tmp_path):
    """Loopback and dedicated Workers allowed: loopback so the page loads at
    all, Workers because that is what is under test."""
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "app.yaml").write_text(
        "browser:\n  allow_loopback: true\n  allow_workers: true\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)


def _execution_context(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(
        task_id="t1",
        step_id="s1",
        workspace_root=str(tmp_path),
        browser_headless=True,
        browser_timeout=30000,
    )


async def _live_page(live: _LiveBrowser, ec: ExecutionContext):
    """A page of a guarded browser context — the path browser.open takes."""
    page = await _get_page(ec)
    live.contexts.append(ec._browser_context)
    return page


async def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0.05)


async def _evaluate_until(page, expression: str, timeout: float = 5.0):
    """``page.evaluate(expression)``, polled until it is truthy."""
    deadline = time.monotonic() + timeout
    while True:
        value = await page.evaluate(expression)
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0.05)


def _screenshots(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "screenshots").glob("*.png"))


# ---------------------------------------------------------------------------
# the switch
# ---------------------------------------------------------------------------


class TestLoopbackSwitch:
    async def test_switch_off_rejects_loopback_at_the_entry(
        self, live_browser, loopback_off, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        result = await BrowserOpen().execute({"url": f"{local_server.base}/"}, ec)

        assert result.success is False
        assert "blocked" in result.error.lower()
        assert local_server.hits == []          # nothing reached the server

    async def test_switch_on_reaches_the_local_server(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)

        result = await BrowserOpen().execute({"url": f"{local_server.base}/"}, ec)

        assert result.success is True
        assert len(result.artifacts) == 1
        assert Path(result.artifacts[0]).is_file()
        assert local_server.hits == ["/"]
        assert ec._browser_egress.tainted is False

    async def test_switch_off_rejects_the_ipv6_loopback_at_the_entry(
        self, live_browser, loopback_off, local_server_v6, tmp_path
    ):
        ec = _execution_context(tmp_path)
        result = await BrowserOpen().execute({"url": f"{local_server_v6.base}/"}, ec)

        assert result.success is False
        assert "blocked" in result.error.lower()
        assert local_server_v6.hits == []

    async def test_switch_on_reaches_an_ipv6_loopback_server(
        self, live_browser, loopback_on, local_server_v6, tmp_path
    ):
        # Chromium reports an IPv6 peer as ``[::1]``: with the switch on that
        # is loopback, not an address the guard cannot judge
        ec = _execution_context(tmp_path)

        result = await BrowserOpen().execute({"url": f"{local_server_v6.base}/"}, ec)

        assert result.success is True
        assert len(result.artifacts) == 1
        assert Path(result.artifacts[0]).is_file()
        assert local_server_v6.hits == ["/"]
        assert ec._browser_egress.tainted is False

    async def test_about_blank_still_opens(self, live_browser, loopback_off, tmp_path):
        result = await BrowserOpen().execute({"url": "about:blank"}, _execution_context(tmp_path))

        assert result.success is True
        assert "title" in result.output
        assert len(result.artifacts) >= 1


# ---------------------------------------------------------------------------
# requests the page makes on its own
# ---------------------------------------------------------------------------


class TestPageRequests:
    async def test_subresources_to_internal_targets_never_leave_the_browser(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)
        failed: list[tuple[str, str | None]] = []
        ec._browser_context.on(
            "requestfailed", lambda request: failed.append((request.url, request.failure))
        )

        await page.goto(f"{local_server.base}/page", wait_until="load")
        await _wait_for(lambda: len(failed) >= 2)

        blocked_urls = {url for url, _failure in failed}
        assert "http://192.0.2.1/x" in blocked_urls
        assert "http://10.0.0.1/x" in blocked_urls
        # aborted by the route handler before they were sent, not failed on the wire
        assert all(
            (failure or "").startswith("net::ERR_BLOCKED_BY_CLIENT") for _url, failure in failed
        )
        # the loopback image is what the switch is for
        assert f"http://127.0.0.1:{local_server.port}/ok.png" not in blocked_urls
        assert local_server.hits.count("/ok.png") == 1
        assert ec._browser_egress.tainted is False

    async def test_redirect_to_an_internal_target_is_not_shown(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)

        result = await BrowserOpen().execute({"url": f"{local_server.base}/redir"}, ec)

        assert result.success is False
        assert "egress" in result.error.lower()
        assert result.artifacts == []
        assert _screenshots(tmp_path) == []
        assert ec._browser_egress.tainted is True
        assert "192.0.2.1" in ec._browser_egress.taint_reason
        assert ec._browser_context.pages == []             # closed after the fact
        assert local_server.hits == ["/redir"]

    async def test_script_navigation_to_an_internal_target_is_blocked_and_taints(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)

        with contextlib.suppress(Exception):
            # the blocked navigation may interrupt goto itself; the page is
            # what matters, not how goto ended
            await page.goto(f"{local_server.base}/js-nav", wait_until="load")
        await _wait_for(lambda: ec._browser_egress.tainted)

        assert not page.url.startswith("http://10.0.0.1")
        assert "10.0.0.1" in ec._browser_egress.taint_reason

        # the taint is sticky: the next browser.open on this context is refused
        result = await BrowserOpen().execute({"url": f"{local_server.base}/"}, ec)

        assert result.success is False
        assert result.error.lower().startswith("blocked by egress guard")
        assert _screenshots(tmp_path) == []

    async def test_script_redirect_to_an_internal_target_closes_the_page_at_the_request(
        self, live_browser, loopback_on, local_server, tmp_path, monkeypatch
    ):
        # a page script's fetch() that 302s to an internal target: the
        # follow-up is never routed, and at the request event its request has
        # already been sent — the request layer is what closes the page, the
        # response layer never gets a say
        internal = LocalServer()
        internal.start()
        try:
            real_validate = browser_egress.validate_url_fast

            def stand_in(url, **kwargs):
                if url.startswith(internal.base + "/"):
                    return False, "test stand-in"
                return real_validate(url, **kwargs)

            monkeypatch.setattr(browser_egress, "validate_url_fast", stand_in)

            ec = _execution_context(tmp_path)
            result = await BrowserOpen().execute(
                {"url": f"{local_server.base}/fetch-hop?to={internal.port}"}, ec
            )
        finally:
            internal.stop()

        assert result.success is False
        assert result.error.startswith("Blocked by egress guard")
        assert "redirect hop" in ec._browser_egress.taint_reason
        assert ec._browser_context.pages == []             # closed at the request layer
        assert internal.hits == ["/secret.png"]            # the blind request did go out


class TestScreenshotRecheck:
    async def test_internal_answer_received_before_the_check_removes_the_screenshot(
        self, live_browser, loopback_on, local_server, tmp_path, monkeypatch
    ):
        # The window browser.open used to leave open: an answer from an internal
        # target is received while the screenshot is taken and the guard's
        # after-the-fact check has not come back yet. Everything on the way is
        # real — the redirect follow-up the browser sends, the response event,
        # the screenshot, the file — except for two things the test forces: a
        # second loopback server stands in for the internal target (the guard
        # is told its peer is internal), and the guard's address lookup for it
        # takes a second instead of a few milliseconds. Left to chance the race
        # did not occur in 312 attempts (reviewer's run): the lookup is faster
        # than decode, paint and capture.
        internal = LocalServer()
        internal.start()
        try:
            real_is_internal = browser_egress.server_addr_is_internal

            def internal_peer(addr, *, allow_loopback: bool = False) -> bool:
                if isinstance(addr, dict) and addr.get("port") == internal.port:
                    return True
                return real_is_internal(addr, allow_loopback=allow_loopback)

            real_server_addr = Response.server_addr

            async def slow_server_addr(self):
                if self.url.startswith(internal.base):
                    await asyncio.sleep(1.0)
                return await real_server_addr(self)

            taken: list[Path] = []
            real_screenshot = Page.screenshot
            loaded = False

            async def screenshot_with_a_late_answer(self, *args, **kwargs):
                nonlocal loaded
                if not loaded:
                    loaded = True
                    await self.evaluate(
                        f"document.getElementById('late').src = '/hop?to={internal.port}'"
                    )
                    await _wait_for(lambda: "/secret.png" in internal.hits)
                    await asyncio.sleep(0.1)             # received, decoded, painted
                shot = await real_screenshot(self, *args, **kwargs)
                taken.append(Path(kwargs["path"]))
                return shot

            monkeypatch.setattr(browser_egress, "server_addr_is_internal", internal_peer)
            monkeypatch.setattr(Response, "server_addr", slow_server_addr)
            monkeypatch.setattr(Page, "screenshot", screenshot_with_a_late_answer)

            ec = _execution_context(tmp_path)
            result = await BrowserOpen().execute({"url": f"{local_server.base}/late"}, ec)
        finally:
            internal.stop()

        assert result.success is False
        assert result.error == (
            f"Blocked by egress guard: response of {internal.base}/secret.png "
            "served by internal address 127.0.0.1"
        )
        assert len(taken) == 1                                 # the picture was taken ...
        assert taken[0].exists() is False                      # ... and is not left behind
        assert _screenshots(tmp_path) == []
        assert result.artifacts == []
        assert ec._browser_egress.tainted is True
        assert ec._browser_context.pages == []                 # closed after the fact


class TestWebSockets:
    async def test_loopback_websocket_is_blocked_while_the_switch_is_off(
        self, live_browser, loopback_off, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)
        # a data: page needs no network, so the switch being off does not stop it
        ws_url = f"ws://127.0.0.1:{local_server.port}/ws"
        html = f"<html><body><script>new WebSocket('{ws_url}');</script></body></html>"

        await page.goto("data:text/html," + quote(html), wait_until="load")
        await asyncio.sleep(0.5)

        assert local_server.ws_handshakes == 0
        assert ec._browser_egress.tainted is False

    async def test_loopback_websocket_connects_with_the_switch_on(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)

        await page.goto(f"{local_server.base}/ws-page", wait_until="load")
        await _wait_for(lambda: local_server.ws_handshakes >= 1)

        assert ec._browser_egress.tainted is False


class TestSharedWorker:
    async def test_page_cannot_create_a_shared_worker(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        # loopback is allowed here and a SharedWorker's traffic is invisible
        # to the guard: only the init script keeps /sw.js from being fetched
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        await page.goto(f"{local_server.base}/shared-worker", wait_until="load")
        await _wait_for(lambda: errors)

        assert "SharedWorker is not a constructor" in errors[0]    # the page script threw
        assert local_server.hits == ["/shared-worker"]             # /sw.js was never asked for
        assert ec._browser_egress.tainted is False


class TestWorkers:
    async def test_page_cannot_create_a_worker_while_the_switch_is_off(
        self, live_browser, loopback_on, local_server, tmp_path
    ):
        # loopback is allowed here so that the page itself loads: allow_workers
        # is not set, so only the init script keeps the Worker from existing
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)

        await page.goto(f"{local_server.base}/worker", wait_until="load")
        await asyncio.sleep(0.3)

        assert await page.evaluate("window.__threw") == "TypeError: Worker is not a constructor"
        assert await page.evaluate("typeof SharedWorker") == "undefined"
        assert local_server.hits == ["/worker"]                 # /w.js was never asked for
        assert ec._browser_egress.tainted is False

    async def test_worker_exists_with_the_switch_on_and_its_fetch_is_still_blocked(
        self, live_browser, workers_on, local_server, tmp_path
    ):
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)
        failed: list[tuple[str, str | None]] = []
        ec._browser_context.on(
            "requestfailed", lambda request: failed.append((request.url, request.failure))
        )

        await page.goto(f"{local_server.base}/worker", wait_until="load")
        started = await _evaluate_until(
            page, "window.__messages.includes('started') && window.__messages"
        )

        assert await page.evaluate("window.__threw") is None
        assert started == ["started"]
        assert local_server.hits[-1] == "/w.js"
        assert await page.evaluate("typeof SharedWorker") == "undefined"

        # the Worker's fetch goes through route() like any other request
        await page.evaluate("window.__worker.postMessage('fetch')")
        await _evaluate_until(page, "window.__messages.find((m) => m.startsWith('fetch '))")

        assert "fetch failed TypeError" in await page.evaluate("window.__messages")
        assert any(
            url == "http://192.0.2.1/worker-fetch"
            and (failure or "").startswith("net::ERR_BLOCKED_BY_CLIENT")
            for url, failure in failed
        ), failed
        assert ec._browser_egress.tainted is False

    async def test_a_workers_websocket_is_seen_by_no_layer(
        self, live_browser, workers_on, local_server, tmp_path, monkeypatch
    ):
        # why the switch is off by default (measured on Playwright 1.62 /
        # Chromium 151): a page's WebSocket is handed to the guard, a Worker's
        # reaches the server and the guard is never asked
        guarded: list[str] = []
        real_handler = BrowserEgressGuard.handle_web_socket

        async def recording(self, ws):
            guarded.append(ws.url)
            await real_handler(self, ws)

        monkeypatch.setattr(BrowserEgressGuard, "handle_web_socket", recording)
        ec = _execution_context(tmp_path)
        page = await _live_page(live_browser, ec)
        ws_url = f"ws://127.0.0.1:{local_server.port}/ws"

        await page.goto(f"{local_server.base}/worker", wait_until="load")
        await _evaluate_until(page, "window.__messages.includes('started')")

        # from the page: the guard is asked, and lets loopback through
        await page.evaluate(f"() => {{ new WebSocket('{ws_url}'); }}")
        await _wait_for(lambda: local_server.ws_handshakes >= 1)
        await asyncio.sleep(0.3)
        assert guarded == [ws_url]

        # from the Worker: the handshake reaches the server all the same
        await page.evaluate("window.__worker.postMessage('ws')")
        await _wait_for(lambda: local_server.ws_handshakes >= 2)
        await asyncio.sleep(0.3)

        assert guarded == [ws_url]                              # not asked a second time
        assert ec._browser_egress.tainted is False

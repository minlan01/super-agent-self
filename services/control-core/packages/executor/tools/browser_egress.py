"""Browser egress guard — keeps every request of a Playwright browser context
off internal targets (loopback, RFC1918, link-local, metadata, CGNAT, ...).

``browser.open`` validates the URL it is handed, but that says nothing about
the requests the page makes afterwards: redirect hops, script-driven
navigations, sub-resources, clicks. ``install()`` therefore hooks the browser
context itself and runs ``ssrf_guard`` on four layers:

* ``context.route("**/*")``       — before the request is sent; unsafe → abort.
* ``context.route_web_socket()``  — ws(s):// handshakes never reach ``route()``.
* ``context.on("request")``       — after the fact: navigation requests and
                                    every redirect follow-up are re-checked
                                    (``request.redirected_from``). A redirect
                                    follow-up is NOT routed (measured on
                                    Playwright 1.62 / Chromium 151): the
                                    browser has already sent its request, so
                                    this check can only stop what comes back.
* ``context.on("response")``      — after the fact: ``response.server_addr()``
                                    is an internal IP → taint + close.

The last two cannot unsend a request; they cut the page off so nothing from
the internal target is handed back (screenshot, text). "Tainted" means the
context tried to reach an internal target; ``browser.open`` reports a tainted
context instead of showing the page.

None of the four sees a SharedWorker (measured on Playwright 1.62 / Chromium
151): the fetches and WebSocket handshakes it makes on its own reach neither
the routes nor the events. A dedicated Worker's fetches do go through
``route()``, but its WebSocket handshakes are seen by no layer at all — not
routed, no event, no taint — and a WebSocket is not bound by the same-origin
policy, so a Worker can read an internal service and post the answers back to
the page. ``install()`` therefore also registers an init script that takes
``SharedWorker`` away from every page before any of its own script runs, and
``Worker`` too unless ``allow_workers`` is set (``browser.allow_workers``).

Fail-closed throughout: an exception inside a handler aborts the route and
closes the socket, an address that cannot be judged counts as internal.

This module must stay importable without Playwright (the tools degrade
gracefully when it is missing), hence the ``Any`` typing.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from packages.policy.ssrf_guard import is_internal_ip, validate_url, validate_url_fast

logger = logging.getLogger(__name__)

# Schemes that never open a network connection. Everything else — including
# file:, view-source: and schemes nobody has heard of — goes through the
# guard, which only knows http/https.
_NON_NETWORK_SCHEMES = frozenset(
    {"about", "data", "blob", "chrome-extension", "chrome", "devtools"}
)

# Verdict cache, keyed by host. A blocked name is not worth re-resolving for
# five minutes, a DNS failure may clear any moment, a safe answer is only
# trusted for as long as a DNS rebinding needs.
_SAFE_TTL = 30.0
_BLOCKED_TTL = 300.0
_DNS_ERROR_TTL = 5.0
_CACHE_MAX = 1024
# ssrf_guard's wording for "the resolver failed", as opposed to "the resolver
# answered with an internal address"
_DNS_ERROR_PREFIXES = ("DNS resolution failed", "DNS lookup error")

# page.close() normally returns within ~20 ms and at once while a navigation
# has not committed yet, but stalls (measured: 0.8 s up to forever) when it is
# called from a response listener and the new document already runs script.
# Anything slower than a normal close escalates to closing the context, which
# always returns at once and takes the page with it.
_PAGE_CLOSE_STALL = 0.5
_CONTEXT_CLOSE_TIMEOUT = 5.0
# longest check the after-the-fact layers are given to settle before
# browser.open decides on the page
_SETTLE_TIMEOUT = 2.0
_LOG_URL_MAX = 200

_WS_CLOSE_CODE = 1008  # policy violation
_WS_CLOSE_REASON = "Blocked by egress guard"

# context.add_init_script(): runs in every page and frame of the context
# before its own script, and in none of its workers. Undefined makes
# ``new SharedWorker(...)`` / ``new Worker(...)`` throw a TypeError, so the
# page gets no worker whose traffic the guard cannot see.
_SHARED_WORKER_DISABLE = "globalThis.SharedWorker = undefined;"
_WORKER_DISABLE = "globalThis.Worker = undefined;"


@dataclass(frozen=True)
class EgressConfig:
    """``allow_loopback`` exempts loopback addresses only (self-testing a
    local server through the browser); private, link-local, metadata and
    CGNAT targets stay blocked either way. Off by default.

    ``allow_workers`` lets pages create dedicated Workers. Off by default:
    no layer of the guard sees a WebSocket opened inside one. With it on the
    Worker's fetches are guarded like any other request.
    """

    allow_loopback: bool = False
    allow_workers: bool = False


def init_script(allow_workers: bool) -> str:
    """The init script ``install()`` registers: never a SharedWorker, a
    Worker only with ``allow_workers``."""
    script = _SHARED_WORKER_DISABLE
    if not allow_workers:
        script += _WORKER_DISABLE
    return script


def _scheme(url: str) -> str:
    return url.partition(":")[0].lower()


def _as_http(url: str) -> str:
    """ws(s):// judged as http(s)://: same host, same port, same resolution."""
    scheme, sep, rest = url.partition("://")
    if sep and scheme.lower() in ("ws", "wss"):
        return ("https://" if scheme.lower() == "wss" else "http://") + rest
    return url


def redact_url(url: str) -> str:
    """URL for the logs: no query string, no fragment, no userinfo."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        if not host:
            return f"{parts.scheme}:{parts.path}"[:_LOG_URL_MAX]
        return f"{parts.scheme}://{host}{port}{parts.path}"[:_LOG_URL_MAX]
    except Exception:
        return "<unparseable url>"


def _cache_key(url: str) -> str | None:
    """ASCII hostname the DNS verdict is cached for, else None.

    Only called once the no-DNS check has passed, so scheme, userinfo and
    address-literal rules cannot change the verdict any more — only the IPs
    the hostname resolves to can, and those do not depend on scheme, port or
    path. For an ASCII hostname ``lower()`` plus dropping the root dot is
    exactly the name ssrf_guard resolves. Non-ASCII (IDN) names are never
    cached: Unicode case folding does not have to be one-to-one, so two
    spellings could share a key while resolving differently.
    """
    try:
        host = urlsplit(url).hostname or ""
    except Exception:
        return None
    if not host.isascii():
        return None
    return host.rstrip(".").lower() or None


def _ttl(safe: bool, reason: str) -> float:
    if safe:
        return _SAFE_TTL
    if reason.startswith(_DNS_ERROR_PREFIXES):
        return _DNS_ERROR_TTL
    return _BLOCKED_TTL


def _peer_ip(addr: Any) -> str:
    """The IP of a ``response.server_addr()`` result, as the guard parses it.

    Chromium reports an IPv6 peer the way a URL spells it — ``[::1]``,
    ``[2606:…]`` — which ``ip_address()`` refuses, and a zone id may follow
    the address. The brackets and the zone go first and nothing else is
    touched: what is left is judged as it stands.
    """
    if not isinstance(addr, dict):
        return ""
    ip = str(addr.get("ipAddress", ""))
    if ip.startswith("[") and ip.endswith("]"):
        ip = ip[1:-1]
    return ip.partition("%")[0]


def server_addr_is_internal(addr: Any, *, allow_loopback: bool = False) -> bool:
    """True if *addr* — ``response.server_addr()`` — is an internal peer.

    No address at all (cache hit, fulfilled route) is not an internal peer;
    an address without an IP cannot be judged and counts as internal.
    """
    if not addr:
        return False
    ip = _peer_ip(addr)
    return not ip or is_internal_ip(ip, allow_loopback=allow_loopback)


def _is_main_frame_navigation(request: Any) -> bool:
    try:
        return bool(request.is_navigation_request()) and request.frame.parent_frame is None
    except Exception:
        # cannot tell (worker-owned request) — assume the worst
        return True


class BrowserEgressGuard:
    """Egress policy for one browser context. Create it through ``install()``."""

    def __init__(self, browser_context: Any, cfg: EgressConfig) -> None:
        self._context = browser_context
        self._allow_loopback = cfg.allow_loopback
        self._allow_workers = cfg.allow_workers
        # host -> (expires_at, safe, reason); only ever touched on the event loop
        self._cache: dict[str, tuple[float, bool, str]] = {}
        self._taint_reason: str | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- state ---------------------------------------------------------------

    @property
    def allow_loopback(self) -> bool:
        return self._allow_loopback

    @property
    def allow_workers(self) -> bool:
        return self._allow_workers

    @property
    def tainted(self) -> bool:
        """True once the context tried to reach an internal target. Sticky."""
        return self._taint_reason is not None

    @property
    def taint_reason(self) -> str | None:
        return self._taint_reason

    def _taint(self, reason: str) -> None:
        if self._taint_reason is None:
            self._taint_reason = reason
            logger.warning("Browser egress guard tainted the context: %s", reason)

    # -- guard verdict -------------------------------------------------------

    async def check(self, url: str) -> tuple[bool, str]:
        """``ssrf_guard`` verdict for *url*; any failure to get one is a block."""
        try:
            return await self._check(url)
        except Exception as exc:
            logger.warning("Egress check failed for %s — %s", redact_url(url), exc)
            return False, f"egress check failed: {type(exc).__name__}"

    async def _check(self, url: str) -> tuple[bool, str]:
        safe, reason = validate_url_fast(url, allow_loopback=self._allow_loopback)
        if not safe:
            # no resolver involved, cheap enough to repeat
            return False, reason
        key = _cache_key(url)
        now = time.monotonic()
        if key is not None:
            hit = self._cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1], hit[2]
        # getaddrinfo blocks: keep it off the event loop
        safe, reason = await asyncio.to_thread(
            validate_url, url, allow_loopback=self._allow_loopback
        )
        if key is not None:
            self._store(key, now + _ttl(safe, reason), safe, reason)
        return safe, reason

    def _store(self, key: str, expires: float, safe: bool, reason: str) -> None:
        if len(self._cache) >= _CACHE_MAX:
            now = time.monotonic()
            for stale in [k for k, entry in self._cache.items() if entry[0] <= now]:
                del self._cache[stale]
            while len(self._cache) >= _CACHE_MAX:
                del self._cache[next(iter(self._cache))]
        self._cache[key] = (expires, safe, reason)

    # -- layer 1: before the request (context.route) --------------------------

    async def handle_route(self, route: Any) -> None:
        request = route.request
        url = request.url
        decided = False
        try:
            if _scheme(url) in _NON_NETWORK_SCHEMES:
                await route.continue_()
                decided = True
                return
            safe, reason = await self.check(_as_http(url))
            if safe:
                await route.continue_()
                decided = True
                return
            logger.info("Egress blocked %s %s — %s", request.method, redact_url(url), reason)
            if _is_main_frame_navigation(request):
                self._taint(f"main frame navigation to {redact_url(url)}: {reason}")
            await route.abort("blockedbyclient")
            decided = True
        except Exception as exc:
            if type(exc).__name__ != "TargetClosedError":
                logger.warning("Egress handler failed for %s — %s; aborting", redact_url(url), exc)
        finally:
            # Playwright holds the request until the route is told, so a route
            # the handler leaves undecided never completes: not after a
            # continue_() that failed, not on a BaseException the clause above
            # does not catch (a cancelled handler), not when a logging handler
            # raises inside that clause.
            if not decided:
                with contextlib.suppress(Exception):
                    await route.abort("blockedbyclient")

    async def handle_web_socket(self, ws: Any) -> None:
        url = ws.url
        decided = False
        try:
            safe, reason = await self.check(_as_http(url))
            if safe:
                ws.connect_to_server()  # a routed socket stays unconnected until told
                decided = True
                return
            logger.info("Egress blocked websocket %s — %s", redact_url(url), reason)
            await ws.close(code=_WS_CLOSE_CODE, reason=_WS_CLOSE_REASON)
            decided = True
        except Exception as exc:
            if type(exc).__name__ != "TargetClosedError":
                logger.warning("Egress websocket handler failed for %s — %s", redact_url(url), exc)
        finally:
            # same as for a route: a socket left undecided would hang in
            # CONNECTING — close it whatever went wrong
            if not decided:
                with contextlib.suppress(Exception):
                    await ws.close(code=_WS_CLOSE_CODE, reason=_WS_CLOSE_REASON)

    # -- layer 2: after the fact (request / response events) ------------------

    def on_request(self, request: Any) -> None:
        try:
            navigation = request.is_navigation_request()
            redirected = request.redirected_from is not None
            recheck = navigation or redirected
        except Exception as exc:
            # cannot tell (worker-owned request, frame gone) — re-check it all
            # the same: a redirect hop must not slip past a failed read
            logger.debug("Egress request listener cannot classify one, re-checking: %s", exc)
            navigation, recheck = True, True
        if recheck:
            self._spawn(self._recheck_request(request, navigation))

    async def _recheck_request(self, request: Any, navigation: bool) -> None:
        kind = "navigation" if navigation else "redirect hop"
        try:
            safe, reason = await self.check(_as_http(request.url))
            if safe:
                return
            self._taint(f"{kind} to {redact_url(request.url)}: {reason}")
            await self._stop(request)
        except Exception as exc:
            self._taint(
                f"{kind} to {redact_url(request.url)}: "
                f"egress recheck failed ({type(exc).__name__})"
            )
            with contextlib.suppress(Exception):
                await self._stop(request)

    def on_response(self, response: Any) -> None:
        self._spawn(self._recheck_response(response))

    async def _recheck_response(self, response: Any) -> None:
        url = response.url
        try:
            addr = await response.server_addr()
        except Exception as exc:
            # typical: the page went away before the driver answered; nothing
            # is left to protect
            logger.debug("Egress response check skipped for %s — %s", redact_url(url), exc)
            return
        if not server_addr_is_internal(addr, allow_loopback=self._allow_loopback):
            return
        ip = _peer_ip(addr) or "?"
        self._taint(f"response of {redact_url(url)} served by internal address {ip}")
        with contextlib.suppress(Exception):
            await self._stop(response.request)

    async def _stop(self, request: Any) -> None:
        """Close the page that issued *request* — the whole context if the
        page cannot be identified."""
        try:
            pages = [request.frame.page]
        except Exception:
            pages = list(self._context.pages)
        for page in pages:
            await self.stop_page(page)

    async def stop_page(self, page: Any) -> None:
        """Close *page* because it must not be used any further. Safe to call
        more than once, for more than one page."""
        try:
            await asyncio.wait_for(page.close(), _PAGE_CLOSE_STALL)
        except TimeoutError:
            logger.warning("Egress guard: page.close() stalled, closing the browser context")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._context.close(), _CONTEXT_CLOSE_TIMEOUT)
        except Exception:
            pass  # page or context already closed

    async def settle(self, timeout: float = _SETTLE_TIMEOUT) -> bool:
        """Let the after-the-fact checks finish — those started so far and the
        ones the browser reports while waiting; False if any is still pending
        after *timeout*."""
        deadline = time.monotonic() + timeout
        while True:
            pending = {task for task in self._tasks if not task.done()}
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.wait(pending, timeout=remaining)

    def _spawn(self, coro: Any) -> None:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception():
                logger.warning("Egress background check failed: %s", t.exception())

        task.add_done_callback(_done)


async def install(browser_context: Any, cfg: EgressConfig) -> BrowserEgressGuard:
    """Hook a guard onto *browser_context*; call it before the first
    ``new_page()``: no request may leave unguarded, and an init script only
    reaches pages created after it is registered."""
    guard = BrowserEgressGuard(browser_context, cfg)
    await browser_context.add_init_script(script=init_script(cfg.allow_workers))
    await browser_context.route("**/*", guard.handle_route)
    await browser_context.route_web_socket("**/*", guard.handle_web_socket)
    browser_context.on("request", guard.on_request)
    browser_context.on("response", guard.on_response)
    return guard

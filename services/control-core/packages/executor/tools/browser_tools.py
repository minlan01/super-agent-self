"""Browser tools for the Controlled Agent Platform.

Provides web browsing capabilities via Playwright with URL safety checks,
screenshot capture, text extraction, and element interaction.

Playwright is an optional dependency. Tools gracefully degrade when unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any

from packages.policy.ssrf_guard import validate_url
from packages.policy.unified_registry import tool_registry

from .base import ExecutionContext, ToolBase, ToolResult
from .browser_egress import EgressConfig, install, redact_url, server_addr_is_internal

logger = logging.getLogger(__name__)

try:
    from playwright.async_api import (
        Page,
        async_playwright,
    )

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

_playwright: Any = None
_browser: Any = None
_browser_lock = asyncio.Lock()

_PLAYWRIGHT_NOT_INSTALLED = (
    "Playwright not installed. Install with: pip install playwright && playwright install"
)


def _is_url_safe(url: str, allow_loopback: bool = False) -> tuple[bool, str]:
    """Check URL against SSRF protection policy (DNS-resolving variant)."""
    return validate_url(url, allow_loopback=allow_loopback)


def _load_browser_switch(key: str) -> bool:
    """``browser.<key>`` from configs/app.yaml, read on every call like the
    web search config.  Anything but an explicit ``true`` — missing key,
    missing file, broken YAML — counts as False."""
    try:
        import yaml

        with open("configs/app.yaml", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        browser = cfg.get("browser")
        return isinstance(browser, dict) and browser.get(key) is True
    except Exception:
        return False


def _load_allow_loopback() -> bool:
    """``browser.allow_loopback``: the egress guard lets loopback through."""
    return _load_browser_switch("allow_loopback")


def _load_allow_workers() -> bool:
    """``browser.allow_workers``: pages may create dedicated Workers."""
    return _load_browser_switch("allow_workers")


# ---------------------------------------------------------------------------
# Browser lifecycle helpers
# ---------------------------------------------------------------------------


async def _get_page(context: ExecutionContext) -> Page:
    """Return a Playwright page, lazily initialising the browser if needed.

    If ``context._browser_context`` is already set (from a prior call),
    a new page is created from that shared context.  Otherwise the browser
    is launched and stored on *context* for reuse.  A new browser context
    gets the egress guard (``context._browser_egress``) before its first
    page exists, so no request can leave unguarded; service workers are
    blocked because their requests bypass request routing, and the guard's
    init script takes ``SharedWorker`` away from every page for the same
    reason, ``Worker`` too unless ``browser.allow_workers`` is true
    (``browser_egress``).  Both switches are read here, each time a context
    is created.
    """
    global _playwright, _browser

    if context._browser_context is not None:
        return await (context._browser_context).new_page()

    async with _browser_lock:
        if _browser is None:
            _playwright = await async_playwright().start()
            _browser = await _playwright.chromium.launch(
                headless=context.browser_headless,
            )
        browser_context = await _browser.new_context(service_workers="block")
        try:
            context._browser_egress = await install(
                browser_context,
                EgressConfig(
                    allow_loopback=_load_allow_loopback(),
                    allow_workers=_load_allow_workers(),
                ),
            )
        except Exception:
            # never leave an unguarded context behind
            with contextlib.suppress(Exception):
                await browser_context.close()
            raise
        context._browser_context = browser_context
    return await context._browser_context.new_page()


async def _guard_verdict(guard: Any) -> str | None:
    """Why a page guarded by *guard* must not be shown, or None when the
    guard's own layers found nothing: waits for the after-the-fact checks
    and reports the taint.  Checks that do not finish count as a block."""
    if not await guard.settle():
        return "egress checks did not settle"
    return guard.taint_reason


async def _loaded_page_verdict(
    guard: Any, page: Page, response: Any, allow_loopback: bool
) -> str | None:
    """Why a loaded page must not be shown, or None when it is clean.

    Three signals: the guard's taint (set by its own layers when a redirect
    hop, a script-driven navigation or a response's peer address turned out
    internal), the page's final URL, and the address the main document was
    actually served from — a name may resolve internally for the browser and
    not for the guard.  Anything that cannot be checked counts as blocked.
    """
    if guard is not None:
        verdict = await _guard_verdict(guard)
        if verdict is not None:
            return verdict
        safe, reason = await guard.check(page.url)
    else:
        safe, reason = _is_url_safe(page.url, allow_loopback)
    if not safe:
        return f"landed on {redact_url(page.url)}: {reason}"
    if response is not None:
        try:
            addr = await response.server_addr()
        except Exception as exc:
            return f"main document address unavailable ({type(exc).__name__})"
        if server_addr_is_internal(addr, allow_loopback=allow_loopback):
            return "main document served by an internal address"
    return None


async def _discard_page(guard: Any, page: Page) -> None:
    """Close a page the egress guard rejected — the whole browser context
    if the page close stalls."""
    try:
        if guard is not None:
            await guard.stop_page(page)
        else:
            await page.close()
    except Exception as exc:
        logger.warning("Error closing page blocked by egress guard: %s", exc)


def _remove_screenshot(path: str) -> None:
    """Delete a screenshot of a page the egress guard rejected.  One that
    cannot be deleted is emptied, so its content is gone either way."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not delete screenshot blocked by egress guard: %s — %s", path, exc)
        with contextlib.suppress(OSError):
            Path(path).write_bytes(b"")


async def _close_browser() -> None:
    """Shut down the shared browser and playwright instance."""
    global _playwright, _browser
    async with _browser_lock:
        if _browser:
            try:
                await _browser.close()
            except Exception as exc:
                logger.warning("Error closing browser: %s", exc)
            _browser = None
        if _playwright:
            try:
                await _playwright.stop()
            except Exception as exc:
                logger.warning("Error stopping playwright: %s", exc)
            _playwright = None


# ---------------------------------------------------------------------------
# Screenshot helper
# ---------------------------------------------------------------------------


def _screenshot_filename(
    context: ExecutionContext,
    tool_name: str,
    args: dict[str, Any],
    suffix: str = "",
) -> str:
    timestamp = int(time.time() * 1000)
    step = args.get("step_order", 0)
    name = f"{context.task_id}_step{step}_{tool_name}_{timestamp}"
    if suffix:
        name = f"{name}_{suffix}"
    return f"{name}.png"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@tool_registry.register(
    category="browser",
    risk_level="low",
    emoji="🌐",
    params_schema={
        "type": "object",
        "required": ["url"],
        "properties": {
            "url": {"type": "string", "description": "URL to open"},
        },
        "additionalProperties": False,
    },
)
class BrowserOpen(ToolBase):
    """Open a URL in the browser and take a screenshot."""

    name = "browser.open"
    description = "Open a URL in the browser"

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        if not PLAYWRIGHT_AVAILABLE:
            return ToolResult(success=False, error=_PLAYWRIGHT_NOT_INSTALLED)

        url: str = args.get("url", "")
        allow_loopback = _load_allow_loopback()
        safe, reason = _is_url_safe(url, allow_loopback)
        if not safe:
            return ToolResult(success=False, error=reason)

        guard = None
        page = None
        try:
            page = await _get_page(context)
            guard = context._browser_egress

            response = await page.goto(url, timeout=context.browser_timeout, wait_until="load")

            # the page is loaded: nothing it did on the way (redirects,
            # script, sub-resources) may have reached past the guard before
            # any of it is shown
            verdict = await _loaded_page_verdict(guard, page, response, allow_loopback)
            if verdict is not None:
                await _discard_page(guard, page)
                return ToolResult(success=False, error=f"Blocked by egress guard: {verdict}")

            title = await page.title()

            screenshot_path = context.screenshots_path
            filename = _screenshot_filename(context, "open", args)
            full_path = f"{screenshot_path}/{filename}"
            await page.screenshot(path=full_path)

            # What the page started after the load event may have been answered
            # from an internal target while the screenshot was taken: the
            # picture is only handed out once the guard is clean again.
            if guard is not None:
                verdict = await _guard_verdict(guard)
                if verdict is not None:
                    _remove_screenshot(full_path)
                    await _discard_page(guard, page)
                    return ToolResult(success=False, error=f"Blocked by egress guard: {verdict}")

            return ToolResult(
                success=True,
                output={"title": title, "url": url},
                artifacts=[full_path],
            )
        except Exception as exc:
            if guard is not None:
                # the guard's own layers may be the reason goto failed; let
                # them finish before deciding what to report
                await guard.settle()
            if guard is not None and guard.tainted:
                await _discard_page(guard, page)
                return ToolResult(
                    success=False,
                    error=f"Blocked by egress guard: {guard.taint_reason}",
                )
            return ToolResult(success=False, error=str(exc))


@tool_registry.register(
    category="browser",
    risk_level="low",
    emoji="🖱️",
    params_schema={
        "type": "object",
        "required": ["selector"],
        "properties": {
            "selector": {"type": "string", "description": "CSS selector"},
            "wait_after": {"type": "integer", "description": "Wait ms after click", "default": 1000},
        },
        "additionalProperties": False,
    },
)
class BrowserClick(ToolBase):
    """Click an element by CSS selector."""

    name = "browser.click"
    description = "Click an element by CSS selector"

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        if not PLAYWRIGHT_AVAILABLE:
            return ToolResult(success=False, error=_PLAYWRIGHT_NOT_INSTALLED)

        selector: str = args.get("selector", "")
        wait_after: int = args.get("wait_after", 1000)

        try:
            page = await _get_page(context)
            await page.wait_for_selector(selector, timeout=context.browser_timeout)

            # Before-screenshot
            before_path = f"{context.screenshots_path}/{_screenshot_filename(context, 'click', args, 'before')}"
            await page.screenshot(path=before_path)

            await page.click(selector)

            await asyncio.sleep(wait_after / 1000)

            # After-screenshot
            after_path = f"{context.screenshots_path}/{_screenshot_filename(context, 'click', args, 'after')}"
            await page.screenshot(path=after_path)

            return ToolResult(
                success=True,
                output={"selector": selector, "wait_after_ms": wait_after},
                artifacts=[before_path, after_path],
            )
        except Exception as exc:
            return ToolResult(success=False, error=str(exc))


@tool_registry.register(
    category="browser",
    risk_level="low",
    emoji="📄",
    params_schema={
        "type": "object",
        "properties": {
            "selectors": {
                "type": "array",
                "items": {"type": "string"},
                "default": ["h1", "article", "table"],
            },
        },
        "additionalProperties": False,
    },
)
class BrowserExtractText(ToolBase):
    """Extract text from the page by CSS selectors."""

    name = "browser.extract_text"
    description = "Extract text from page by selectors"

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        if not PLAYWRIGHT_AVAILABLE:
            return ToolResult(success=False, error=_PLAYWRIGHT_NOT_INSTALLED)

        selectors: list[str] = args.get("selectors", ["h1", "article", "table"])
        result: dict[str, Any] = {}

        try:
            page = await _get_page(context)

            for sel in selectors:
                elements = await page.query_selector_all(sel)
                if not elements:
                    result[sel] = None
                    continue

                # Special handling for tables — structured row data
                if sel.lower() == "table" or sel == "table":
                    rows: list[list[str]] = []
                    for el in elements:
                        trs = await el.query_selector_all("tr")
                        for tr in trs:
                            cells = await tr.query_selector_all("th, td")
                            row = [await cell.inner_text() for cell in cells]
                            if row:
                                rows.append(row)
                    result[sel] = rows if rows else None
                else:
                    texts: list[str] = []
                    for el in elements:
                        text = await el.inner_text()
                        if text.strip():
                            texts.append(text.strip())
                    result[sel] = texts if texts else None

            return ToolResult(success=True, output=result)
        except Exception as exc:
            return ToolResult(success=False, error=str(exc))


@tool_registry.register(
    category="browser",
    risk_level="low",
    emoji="📸",
    params_schema={
        "type": "object",
        "properties": {
            "full_page": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
)
class BrowserScreenshot(ToolBase):
    """Take a screenshot of the current page."""

    name = "browser.screenshot"
    description = "Take a screenshot"

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        if not PLAYWRIGHT_AVAILABLE:
            return ToolResult(success=False, error=_PLAYWRIGHT_NOT_INSTALLED)

        full_page: bool = args.get("full_page", False)

        try:
            page = await _get_page(context)
            filename = _screenshot_filename(context, "screenshot", args)
            full_path = f"{context.screenshots_path}/{filename}"
            await page.screenshot(path=full_path, full_page=full_page)

            return ToolResult(
                success=True,
                output={"screenshot": full_path, "full_page": full_page},
                artifacts=[full_path],
            )
        except Exception as exc:
            return ToolResult(success=False, error=str(exc))

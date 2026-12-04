"""Web Extract Tool — fetch and extract content from a URL.

Adapted from Hermes Agent's web_tools.py.
Combines web search results with content extraction in one tool.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

import httpx

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.ssrf_guard import validate_url
from packages.policy.unified_registry import tool_registry

MAX_CONTENT_CHARS = 8000
REQUEST_TIMEOUT = 15
MAX_REDIRECTS = 5

# HTML tag stripping pattern
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\n{3,}")


def _strip_html(html: str) -> str:
    """Extract readable text from HTML."""
    # Remove script/style blocks
    text = _SCRIPT_RE.sub("", html)
    # Remove all HTML tags
    text = _TAG_RE.sub(" ", text)
    # Collapse whitespace
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


@tool_registry.register(
    category="web",
    risk_level="low",
    emoji="🌐",
    params_schema={
        "type": "object",
        "required": ["url"],
        "properties": {
            "url": {
                "type": "string",
                "description": "URL to fetch and extract content from",
            },
            "max_chars": {
                "type": "integer",
                "description": f"Maximum content to return (default {MAX_CONTENT_CHARS})",
                "minimum": 500,
                "maximum": 20000,
            },
        },
    },
)
class WebExtractTool(ToolBase):
    """Fetch a URL and extract readable text content."""

    name = "web.extract"
    description = (
        "Fetch content from a URL and extract readable text. "
        "Removes HTML tags, scripts, and styles. Returns clean text."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        url = args.get("url", "").strip()
        max_chars = min(int(args.get("max_chars", MAX_CONTENT_CHARS)), 20000)

        if not url:
            return ToolResult(success=False, error="URL is required")

        # Add https:// if missing
        if not url.startswith(("http://", "https://")):
            url = "https://" + url

        # Safety check (W1: unified SSRF guard, DNS-resolving variant)
        safe, reason = validate_url(url)
        if not safe:
            return ToolResult(success=False, error=f"URL blocked: {reason}")

        try:
            # W1: follow redirects hop-by-hop so every Location target is
            # re-checked by the guard before the next request is sent.
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
                headers={"User-Agent": "Mozilla/5.0 (compatible; SuperSelfAgent/1.0)"},
            ) as client:
                current_url = url
                for _ in range(MAX_REDIRECTS + 1):
                    resp = await client.get(current_url)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if location:
                            current_url = urljoin(current_url, location)
                            safe, reason = validate_url(current_url)
                            if not safe:
                                return ToolResult(
                                    success=False,
                                    error=f"Redirect blocked by SSRF guard: {reason}",
                                )
                            continue
                        break
                    break
                else:
                    return ToolResult(
                        success=False,
                        error=f"Too many redirects (>{MAX_REDIRECTS}) fetching {url}",
                    )

            if resp.status_code != 200:
                return ToolResult(
                    success=False,
                    error=f"HTTP {resp.status_code} fetching {url}",
                )

            content_type = resp.headers.get("content-type", "")

            if "text/html" in content_type:
                text = _strip_html(resp.text)
            elif "application/json" in content_type:
                text = resp.text
            elif "text/" in content_type:
                text = resp.text
            else:
                text = f"[Binary content: {content_type}, {len(resp.content)} bytes]"

            # Truncate
            if len(text) > max_chars:
                text = text[:max_chars] + "\n… [truncated]"

            title_match = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL)
            title = title_match.group(1).strip() if title_match else ""

            return ToolResult(
                success=True,
                output=text,
            )

        except httpx.TimeoutException:
            return ToolResult(success=False, error=f"Request timed out ({REQUEST_TIMEOUT}s)")
        except httpx.ConnectError:
            return ToolResult(success=False, error=f"Cannot connect to {url}")
        except Exception as e:
            return ToolResult(success=False, error=f"Fetch failed: {e}")

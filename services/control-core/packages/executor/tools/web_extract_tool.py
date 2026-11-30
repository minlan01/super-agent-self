"""Web Extract Tool — fetch and extract content from a URL.

Adapted from Hermes Agent's web_tools.py.
Combines web search results with content extraction in one tool.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import httpx

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

MAX_CONTENT_CHARS = 8000
REQUEST_TIMEOUT = 15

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


def _is_safe_url(url: str) -> tuple[bool, str]:
    """Check URL safety (no internal addresses)."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, f"Only http/https supported, got: {parsed.scheme}"
        host = parsed.hostname or ""
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return False, "Internal addresses are not allowed"
        if host.startswith("192.168.") or host.startswith("10.") or host.startswith("172.16."):
            return False, "Private network addresses are not allowed"
        return True, ""
    except Exception as e:
        return False, f"Invalid URL: {e}"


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

        # Safety check
        safe, reason = _is_safe_url(url)
        if not safe:
            return ToolResult(success=False, error=f"URL blocked: {reason}")

        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (compatible; SuperSelfAgent/1.0)"},
            ) as client:
                resp = await client.get(url)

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

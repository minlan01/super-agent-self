"""Web search tool — multi-backend web search."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

from packages.policy.unified_registry import tool_registry

from .base import ExecutionContext, ToolBase, ToolResult

logger = logging.getLogger(__name__)

_websearch_client: Any | None = None
_websearch_client_lock = threading.Lock()


async def _get_websearch_client() -> Any:
    import httpx
    global _websearch_client
    with _websearch_client_lock:
        if _websearch_client is None or _websearch_client.is_closed:
            _websearch_client = httpx.AsyncClient(
                timeout=15,
                limits=httpx.Limits(max_connections=3, max_keepalive_connections=1),
            )
    return _websearch_client


@tool_registry.register(
    category="web",
    risk_level="low",
    emoji="🔍",
    params_schema={
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {"type": "integer", "description": "Max results (1-10)", "default": 5},
        },
        "additionalProperties": False,
    },
)
class WebSearch(ToolBase):
    """Search the web for information using multiple backends."""

    name = "web.search"
    description = "Search the web for information"

    # Optional engine override; None = detect dynamically per call.
    _engines: list[str] | None = None

    @staticmethod
    def _load_config() -> dict[str, Any]:
        try:
            import yaml

            with open("configs/search.yaml", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception:
            return {}

    @classmethod
    def _detect_engines(cls) -> list[str]:
        """Engines in config order, filtered by availability (dynamic per call).

        brave: needs BRAVE_API_KEY; searxng: needs enabled+base_url in
        configs/search.yaml (self-hosted, user-trusted — NOT SSRF-guarded);
        bing/duckduckgo: keyless (bing preferred from CN networks).
        """
        cfg = cls._load_config()
        order = cfg.get("engine_order") or ["brave", "searxng", "bing", "duckduckgo"]
        available: list[str] = []
        for name in order:
            if name == "brave" and os.environ.get("BRAVE_API_KEY"):
                available.append(name)
            elif name == "searxng":
                sx = (cfg.get("engines", {}).get("searxng", {}) or {})
                if sx.get("enabled") and sx.get("base_url"):
                    available.append(name)
            elif name in ("bing", "duckduckgo"):
                available.append(name)
        return available or ["bing", "duckduckgo"]

    async def _search_searxng(self, query: str, max_results: int) -> list[dict]:
        """Search via a self-hosted SearXNG instance (JSON API)."""
        cfg = self._load_config()
        base = (cfg.get("engines", {}).get("searxng", {}) or {}).get("base_url", "")
        if not base:
            return []

        results = []
        try:
            client = await _get_websearch_client()
            resp = await client.get(
                base.rstrip("/") + "/search",
                params={"q": query, "format": "json", "safesearch": "1"},
            )
            resp.raise_for_status()
            for item in resp.json().get("results", [])[:max_results]:
                results.append({
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "snippet": item.get("content", ""),
                    "engine": "searxng",
                })
        except Exception as exc:
            logger.warning("SearXNG search failed: %s", exc)
        return results

    async def _search_bing(self, query: str, max_results: int) -> list[dict]:
        """Keyless Bing web search (cn.bing.com HTML, zero-dependency parse).

        Added in batch 20: duckduckgo.com is unreachable from CN networks —
        bing keeps web.search keyless AND reachable for this machine.
        """
        import html as _html
        import re as _re

        results: list[dict] = []
        try:
            client = await _get_websearch_client()
            resp = await client.get(
                "https://cn.bing.com/search",
                params={"q": query, "count": max_results},
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0 Safari/537.36"
                    ),
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
                follow_redirects=True,
            )
            resp.raise_for_status()
            page = resp.text
            pattern = _re.compile(
                r'<h2[^>]*><a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a></h2>',
                _re.S,
            )
            for m in pattern.finditer(page):
                url = m.group(1)
                from urllib.parse import urlparse

                host = urlparse(url).netloc.lower()
                if "bing.com" in host or "microsoft.com/msn" in host:
                    continue  # bing's own redirect/ads rows
                title = _html.unescape(_re.sub(r"<[^>]+>", "", m.group(2))).strip()
                snippet = ""
                tail = page[m.end(): m.end() + 2000]
                sm = _re.search(r"<p[^>]*>(.*?)</p>", tail, _re.S)
                if sm:
                    snippet = _html.unescape(
                        _re.sub(r"<[^>]+>", "", sm.group(1))
                    ).strip()[:300]
                if title:
                    results.append({
                        "title": title, "url": url,
                        "snippet": snippet, "engine": "bing",
                    })
                if len(results) >= max_results:
                    break
        except Exception as exc:
            logger.warning("Bing search failed: %s", exc)
        return results

    async def _search_duckduckgo(self, query: str, max_results: int) -> list[dict]:
        try:
            from duckduckgo_search import DDGS  # type: ignore[import-untyped]
        except ImportError:
            logger.warning("duckduckgo-search not installed, skipping")
            return []

        results = []
        try:
            def _do_search():
                with DDGS() as ddgs:
                    return list(ddgs.text(query, max_results=max_results))

            ddg_results = await asyncio.to_thread(_do_search)
            for r in ddg_results:
                results.append({
                    "title": r.get("title", ""),
                    "url": r.get("href", ""),
                    "snippet": r.get("body", ""),
                    "engine": "duckduckgo",
                })
        except Exception as exc:
            logger.warning("DuckDuckGo search failed: %s", exc)
        return results

    async def _search_brave(self, query: str, max_results: int) -> list[dict]:
        """Search via Brave Search API."""
        import httpx

        api_key = os.environ.get("BRAVE_API_KEY", "")
        if not api_key:
            return []

        results = []
        try:
            client = await _get_websearch_client()
            resp = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": max_results},
                headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("web", {}).get("results", []):
                results.append({
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "snippet": item.get("description", ""),
                    "engine": "brave",
                })
        except Exception as exc:
            logger.warning("Brave search failed: %s", exc)
        return results

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        query: str = args.get("query", "").strip()
        if not query:
            return ToolResult(success=False, error="query is required")

        max_results = max(1, min(int(args.get("max_results", 5)), 10))

        # engines detected per call so a key/config change applies without restart;
        # an explicit instance override (_engines) wins so callers/tests can pin
        # the engine list and avoid live network probes.
        engines = self._engines if self._engines is not None else self._detect_engines()
        for engine_name in engines:
            if engine_name == "duckduckgo":
                results = await self._search_duckduckgo(query, max_results)
            elif engine_name == "brave":
                results = await self._search_brave(query, max_results)
            elif engine_name == "searxng":
                results = await self._search_searxng(query, max_results)
            elif engine_name == "bing":
                results = await self._search_bing(query, max_results)
            else:
                continue

            if results:
                flagged = self._flag_injections(results)
                note = (
                    " ⚠ 部分结果摘要疑似包含提示注入，已标记，谨慎采信"
                    if flagged
                    else ""
                )
                return ToolResult(
                    success=True,
                    output=(
                        f"web.search[{engine_name}] for '{query}':{note}\n"
                        + "\n".join(
                            f"{i+1}. {r['title']}\n   {r['url']}\n   {r['snippet']}"
                            + ("   [⚠ 疑似注入]" if r.get("injection_suspect") else "")
                            for i, r in enumerate(results)
                        )
                    ),
                )

        return ToolResult(
            success=False,
            error=f"No results found for query: {query} (engines tried: {', '.join(engines)})",
        )

    @staticmethod
    def _flag_injections(results: list[dict]) -> int:
        """P4 (batch 20): external snippets are an injection channel — scan
        each title+snippet with the command_safety injection patterns and
        flag suspects instead of silently trusting them."""
        try:
            from packages.policy.command_safety import CommandSafetyChecker

            checker = CommandSafetyChecker()
        except Exception:
            return 0
        flagged = 0
        for r in results:
            text = f"{r.get('title', '')} {r.get('snippet', '')}"
            ok, _ = checker.check_injection(text)
            if not ok:
                r["injection_suspect"] = True
                flagged += 1
        return flagged

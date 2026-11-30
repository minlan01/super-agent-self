"""Clipboard Tool — read the Windows clipboard on demand (E8).

The agent can pull the user's clipboard content when they say things like
"帮我把这段整理成表格". On-demand read only — never background monitoring,
so there is no privacy surface beyond an explicit user request.
"""

from __future__ import annotations

import asyncio
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_MAX_CLIPBOARD_CHARS = 5000


def _read_clipboard() -> str:
    import subprocess

    proc = subprocess.run(
        [
            "powershell", "-NoProfile", "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "Get-Clipboard -Raw -ErrorAction SilentlyContinue",
        ],
        capture_output=True,
        timeout=15,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    return proc.stdout.decode("utf-8", errors="replace").strip("\r\n\x00")


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="📋",
    params_schema={
        "type": "object",
        "properties": {
            "max_chars": {
                "type": "integer",
                "description": f"Truncate content to this length (default {_MAX_CLIPBOARD_CHARS})",
            },
        },
    },
)
class ClipboardReadTool(ToolBase):
    """Read the current clipboard text (user-initiated requests only)."""

    name = "clipboard.read"
    description = (
        "Read the text currently on the user's clipboard. Use when the user "
        "says things like '把这段/把刚才复制的... 处理一下'. On-demand read "
        "only; if the clipboard is empty or non-text, says so."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        try:
            limit = min(max(int(args.get("max_chars", _MAX_CLIPBOARD_CHARS)), 100), 20000)
        except (TypeError, ValueError):
            limit = _MAX_CLIPBOARD_CHARS
        try:
            text = await asyncio.to_thread(_read_clipboard)
        except Exception as e:
            return ToolResult(success=False, error=f"clipboard read failed: {e}")
        if not text:
            return ToolResult(
                success=True,
                output="(clipboard is empty or contains non-text data)",
            )
        truncated = len(text) > limit
        return ToolResult(
            success=True,
            output=text[:limit] + ("\n…[truncated]" if truncated else ""),
        )

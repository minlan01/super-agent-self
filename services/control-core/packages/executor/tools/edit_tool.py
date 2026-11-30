"""File Edit Tool — three-tier fuzzy text replacement (E5).

Codex apply_patch seek_sequence idea, scaled down: replace old_text with
new_text using exact matching first, then whitespace-normalized line
matching, then a fuzzy single-pass scan. Absolute paths allowed for
sandbox-whitelisted locations (same policy as file.write_markdown).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_MAX_FILE = 2 * 1024 * 1024  # 2MB


def _normalize_block(text: str) -> str:
    """Collapse internal whitespace per line + drop blank lines — used for
    tier-2 matching so indentation-only differences still hit."""
    lines = [" ".join(l.split()) for l in text.splitlines()]
    return "\n".join(l for l in lines if l)


def _fuzzy_replace(content: str, old: str, new: str) -> tuple[str, int] | None:
    """Tier-2/3: find `old` (whitespace-insensitive) and replace once."""
    target_lines = [l for l in _normalize_block(old).splitlines() if l]
    if not target_lines:
        return None
    src_lines = content.splitlines(keepends=True)
    norm_src = [_normalize_block(l) for l in src_lines]

    i = 0
    while i <= len(norm_src) - len(target_lines):
        window = [l for l in norm_src[i : i + len(target_lines)] if l]
        if window == target_lines:
            # found a fuzzy match spanning norm-lines i..i+len-1
            end = i + len(target_lines)
            # trim trailing blank lines included in the window span
            while end < len(src_lines) and not norm_src[end]:
                end += 1
            replaced = "".join(src_lines[:i]) + new + "\n" + "".join(src_lines[end:])
            return replaced, 1
        i += 1
    return None


@tool_registry.register(
    category="file",
    risk_level="medium",
    emoji="✏️",
    params_schema={
        "type": "object",
        "required": ["path", "old_text", "new_text"],
        "properties": {
            "path": {"type": "string", "description": "File path (relative to workspace, or whitelisted absolute)"},
            "old_text": {"type": "string", "description": "Text to find (a few lines of context beats one word)"},
            "new_text": {"type": "string", "description": "Replacement text"},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence (default first only)"},
        },
    },
)
class FileEditTool(ToolBase):
    """Edit a text file by replacing a snippet (exact → normalized → fuzzy)."""

    name = "file.edit"
    description = (
        "Edit an existing text file by replacing old_text with new_text. "
        "Matching is exact first, then whitespace-insensitive — include a "
        "few lines of context around the change for reliable placement."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        raw_path = str(args.get("path", "")).strip()
        old = str(args.get("old_text", ""))
        new = str(args.get("new_text", ""))
        replace_all = bool(args.get("replace_all", False))
        if not raw_path or not old:
            return ToolResult(success=False, error="path and old_text are required")

        p = Path(raw_path)
        if p.is_absolute():
            from packages.security.sandbox_whitelist import SandboxWhitelist

            data_dir = str(Path(__file__).resolve().parents[3] / "data")
            allowed, reason = SandboxWhitelist(data_dir).check(str(p))
            if not allowed:
                return ToolResult(success=False, error=f"path not allowed: {reason}")
        else:
            p = Path(context.workspace_root) / raw_path

        if not p.is_file():
            return ToolResult(success=False, error=f"file not found: {p}")
        if p.stat().st_size > _MAX_FILE:
            return ToolResult(success=False, error="file too large (max 2MB)")

        try:
            content = await asyncio.to_thread(p.read_text, "utf-8")
        except UnicodeDecodeError:
            content = await asyncio.to_thread(p.read_text, "utf-8", "replace")

        count = 0
        tier = ""
        if old in content:
            tier = "exact"
            if replace_all:
                count = content.count(old)
                content = content.replace(old, new)
            else:
                count = 1
                content = content.replace(old, new, 1)
        else:
            res = _fuzzy_replace(content, old, new)
            if res is None:
                return ToolResult(
                    success=False,
                    error="old_text not found (tried exact and whitespace-insensitive matching)",
                )
            tier = "fuzzy"
            content, count = res

        await asyncio.to_thread(p.write_text, content, "utf-8")
        return ToolResult(
            success=True,
            output=f"Edited {p} ({count} replacement, {tier} match).",
            artifacts=[str(p)],
        )

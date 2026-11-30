"""File Locate Tool — find files by name across user directories (E10).

"我电脑里那个 xxx 文件在哪" — a pruned, time-capped walk over the user
profile (Desktop / Documents / Downloads / Pictures first, then the wider
profile), skipping heavy directories (AppData, caches, venvs, node_modules).
No external dependencies (Everything es.exe / ripgrep are faster but not
guaranteed present — pure Python keeps the sidecar self-contained).
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_PRUNE_DIRS = {
    "appdata", "node_modules", "__pycache__", ".git", ".venv", "venv",
    ".cache", "site-packages", "windowsapps", "$recycle.bin", "temp",
}
_MAX_RESULTS = 20
_TIME_BUDGET_S = 8.0

_PRIORITY_DIRS = ["Desktop", "Documents", "Downloads", "Pictures", "Videos"]


def _name_matches(filename: str, needle: str) -> bool:
    """Plain containment comparison (no SQL / no eval anywhere here)."""
    return needle in filename


def _walk(root: Path, needle: str, results: list[str], deadline: float) -> None:
    if time.monotonic() > deadline or len(results) >= _MAX_RESULTS:
        return
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        if len(results) >= _MAX_RESULTS or time.monotonic() > deadline:
            return
        name = entry.name
        if entry.is_dir(follow_symlinks=False):
            if name.lower() in _PRUNE_DIRS or name.startswith("."):
                continue
            _walk(Path(entry.path), needle, results, deadline)
        else:
            if _name_matches(name.lower(), needle):
                results.append(entry.path)


def _locate(needle: str) -> list[str]:
    home = Path.home()
    results: list[str] = []
    deadline = time.monotonic() + _TIME_BUDGET_S

    # priority directories first
    for d in _PRIORITY_DIRS:
        p = home / d
        if p.is_dir():
            _walk(p, needle, results, deadline)
    # then the whole profile (pruned)
    if len(results) < _MAX_RESULTS:
        _walk(home, needle, results, deadline)
    # common extra roots on D:
    for extra in ("D:\\",):
        if len(results) >= _MAX_RESULTS:
            break
        root = Path(extra)
        if root.is_dir():
            _walk(root, needle, results, deadline)
    return results


@tool_registry.register(
    category="file",
    risk_level="low",
    emoji="🗂",
    params_schema={
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {
                "type": "string",
                "description": "File name (or part of it) to search for, e.g. '报告.docx' or 'setup'",
            },
        },
    },
)
class FileLocateTool(ToolBase):
    """Locate files by name across the user's directories."""

    name = "file.locate"
    description = (
        "Find files on this computer by (partial) file name. Searches "
        "Desktop/Documents/Downloads first, then the user profile, then D:\\ "
        "with an 8-second budget. Returns up to 20 full paths. Read-only."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        needle = str(args.get("name", "")).strip().lower()
        if not needle:
            return ToolResult(success=False, error="name is required")

        try:
            results = await asyncio.to_thread(_locate, needle)
        except Exception as e:
            return ToolResult(success=False, error=f"locate failed: {e}")

        if not results:
            return ToolResult(success=True, output=f"No files matching '{needle}' found.")
        lines = [f"Found {len(results)} match(es) for '{needle}':"]
        lines.extend(f"- {r}" for r in results)
        return ToolResult(success=True, output="\n".join(lines))

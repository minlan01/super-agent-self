"""File Diff — show what files the agent has changed.

Simplified from Hermes working_diff. Tracks file modifications
across the session and reports them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _changes_log() -> Path:
    import os

    p = Path(os.environ.get("ZCODE_DATA_DIR", "")) / "file_changes.json"
    if not p.exists():
        p.write_text("[]", encoding="utf-8")
    return p


def _load_changes() -> list[dict]:
    try:
        return json.loads(_changes_log().read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_changes(changes: list[dict]) -> None:
    # Keep last 100 changes
    _changes_log().write_text(
        json.dumps(changes[-100:], ensure_ascii=False, indent=2), encoding="utf-8"
    )


@tool_registry.register(
    category="file",
    risk_level="low",
    emoji="📊",
    params_schema={
        "type": "object",
        "required": ["action"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["track", "list", "clear"],
                "description": "What to do",
            },
            "path": {
                "type": "string",
                "description": "For track: file path that was changed",
            },
            "change_type": {
                "type": "string",
                "enum": ["created", "modified", "deleted"],
                "description": "For track: what happened to the file",
            },
        },
    },
)
class FileDiffTool(ToolBase):
    """Track and report file changes made during the session."""

    name = "file.diff"
    description = (
        "Track and list file changes. Actions: track (path + change_type), "
        "list (all changes this session), clear (reset log). "
        "The file tools call track automatically after modifications."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        action = str(args.get("action", "")).lower()

        if action == "track":
            return self._track(args)
        elif action == "list":
            return self._list()
        elif action == "clear":
            _save_changes([])
            return ToolResult(success=True, output="Change log cleared")
        return ToolResult(success=False, error=f"Unknown action: {action}")

    def _track(self, args: dict) -> ToolResult:
        path = str(args.get("path", "")).strip()
        change_type = str(args.get("change_type", "modified")).strip()

        if not path:
            return ToolResult(success=False, error="path is required for track")

        changes = _load_changes()
        changes.append({
            "path": path,
            "change_type": change_type,
            "timestamp": datetime.now(UTC).isoformat(),
        })
        _save_changes(changes)

        icons = {"created": "➕", "modified": "✏️", "deleted": "🗑"}
        icon = icons.get(change_type, "📝")
        return ToolResult(success=True, output=f"{icon} Tracked: {change_type} {path}")

    def _list(self) -> ToolResult:
        changes = _load_changes()
        if not changes:
            return ToolResult(success=True, output="No file changes tracked yet.")

        # Group by change type
        created = [c for c in changes if c["change_type"] == "created"]
        modified = [c for c in changes if c["change_type"] == "modified"]
        deleted = [c for c in changes if c["change_type"] == "deleted"]

        lines = [f"File changes ({len(changes)} total):"]

        if created:
            lines.append(f"\n  ➕ Created ({len(created)}):")
            for c in created[-10:]:
                lines.append(f"     {c['path']}")

        if modified:
            lines.append(f"\n  ✏️ Modified ({len(modified)}):")
            for c in modified[-10:]:
                lines.append(f"     {c['path']}")

        if deleted:
            lines.append(f"\n  🗑 Deleted ({len(deleted)}):")
            for c in deleted[-10:]:
                lines.append(f"     {c['path']}")

        return ToolResult(success=True, output="\n".join(lines))

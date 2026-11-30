"""File Watch tool (F2-3) — registers a one-shot watch via WatchService."""

from __future__ import annotations

import time
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.kernel.watchdog_tools import get_watch_service
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="👀",
    params_schema={
        "type": "object",
        "required": ["path"],
        "properties": {
            "path": {"type": "string", "description": "File or directory path to watch"},
            "events": {
                "type": "array",
                "items": {"type": "string", "enum": ["changed", "created", "deleted"]},
                "description": "Events to watch (default ['changed'])",
            },
        },
    },
)
class FileWatchTool(ToolBase):
    """Be notified when a file appears/changes/disappears (fires once)."""

    name = "file.watch"
    description = (
        "Watch a file or directory — when it is created, changed, or "
        "deleted (per the events list), you and the user get notified. "
        "One-shot: the watch unregisters after firing."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        path = str(args.get("path", "")).strip()
        if not path:
            return ToolResult(success=False, error="path is required")
        events = [str(e) for e in (args.get("events") or ["changed"])]
        wid = f"w-{context.task_id}-{int(time.time() * 1000) % 100000}"
        reg = get_watch_service().watch(wid, path, events)
        if reg is None:
            return ToolResult(
                success=False,
                error="events must contain at least one of changed/created/deleted",
            )
        return ToolResult(
            success=True,
            output=f"Watching '{path}' for {reg['events']} — will notify once when it fires.",
        )

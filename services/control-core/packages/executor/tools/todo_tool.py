"""Todo Tool — Agent-managed task list for planning and tracking.

Adapted from Hermes Agent's todo_tool.py (MIT license).
The agent uses this to decompose complex tasks, track progress,
and maintain focus across long conversations.
"""

from __future__ import annotations

import json
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult

VALID_STATUSES = {"pending", "in_progress", "completed", "cancelled"}
MAX_TODO_CONTENT_CHARS = 4000
MAX_TODO_ITEMS = 256
_TRUNCATION = "… [truncated]"

# Per-session stores (session_id -> TodoStore)
_stores: dict[str, TodoStore] = {}


class TodoStore:
    """In-memory todo list, one per session. List position = priority."""

    def __init__(self):
        self._items: list[dict[str, str]] = []

    def write(self, todos: list[dict[str, Any]], merge: bool = False) -> list[dict[str, str]]:
        if not merge:
            self._items = [self._validate(t) for t in self._dedupe(todos)]
        else:
            existing = {i["id"]: i for i in self._items}
            for t in self._dedupe(todos):
                tid = str(t.get("id", "")).strip()
                if not tid:
                    continue
                if tid in existing:
                    if t.get("content"):
                        existing[tid]["content"] = self._cap(str(t["content"]).strip())
                    if t.get("status") and str(t["status"]).lower() in VALID_STATUSES:
                        existing[tid]["status"] = str(t["status"]).lower()
                else:
                    v = self._validate(t)
                    existing[v["id"]] = v
                    self._items.append(v)

        if len(self._items) > MAX_TODO_ITEMS:
            self._items = self._items[:MAX_TODO_ITEMS]
        return self.read()

    def read(self) -> list[dict[str, str]]:
        return [i.copy() for i in self._items]

    def format_display(self) -> str:
        """Render as markdown checklist."""
        if not self._items:
            return "(empty todo list)"
        markers = {"completed": "[x]", "in_progress": "[>]", "pending": "[ ]", "cancelled": "[~]"}
        lines = []
        for item in self._items:
            m = markers.get(item["status"], "[?]")
            lines.append(f"- {m} {item['id']}. {item['content']}")
        return "\n".join(lines)

    def format_injection(self) -> str | None:
        """Active-only list for context compression re-injection."""
        active = [i for i in self._items if i["status"] in ("pending", "in_progress")]
        if not active:
            return None
        markers = {"in_progress": "[>]", "pending": "[ ]"}
        lines = ["[Active task list — preserved across context compression]"]
        for item in active:
            lines.append(f"- {markers.get(item['status'], '[ ]')} {item['id']}. {item['content']}")
        return "\n".join(lines)

    @staticmethod
    def _cap(content: str) -> str:
        if len(content) > MAX_TODO_CONTENT_CHARS:
            return content[: MAX_TODO_CONTENT_CHARS - len(_TRUNCATION)] + _TRUNCATION
        return content

    @staticmethod
    def _validate(item: dict[str, Any]) -> dict[str, str]:
        if not isinstance(item, dict):
            return {"id": "?", "content": "(invalid)", "status": "pending"}
        tid = str(item.get("id", "")).strip() or "?"
        content = str(item.get("content", "")).strip() or "(no description)"
        content = TodoStore._cap(content)
        status = str(item.get("status", "pending")).strip().lower()
        if status not in VALID_STATUSES:
            status = "pending"
        return {"id": tid, "content": content, "status": status}

    @staticmethod
    def _dedupe(todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last: dict[str, int] = {}
        for i, item in enumerate(todos):
            tid = str(item.get("id", "")).strip() or "?" if isinstance(item, dict) else f"?{i}"
            last[tid] = i
        return [todos[i] for i in sorted(last.values())]


def _get_store(session_id: str = "default") -> TodoStore:
    if session_id not in _stores:
        _stores[session_id] = TodoStore()
    return _stores[session_id]


from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="planning",
    risk_level="low",
    emoji="📋",
    params_schema={
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Unique item identifier"},
                        "content": {"type": "string", "description": "Task description"},
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed", "cancelled"],
                        },
                    },
                },
                "description": "Provide to write the todo list. Omit to read current list.",
            },
            "merge": {
                "type": "boolean",
                "description": "If true, update existing items by id instead of replacing. Default false.",
            },
        },
    },
)
class TodoTool(ToolBase):
    """Agent-managed task list for planning and tracking."""

    name = "todo"
    description = (
        "Manage your task list. Provide 'todos' to write (replace or merge), "
        "omit to read the current list. Use this to plan multi-step tasks."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        session_id = getattr(context, "session_id", "default") or "default"
        store = _get_store(session_id)

        todos = args.get("todos")
        if todos is not None:
            if not isinstance(todos, list):
                return ToolResult(success=False, error="todos must be an array")
            merge = bool(args.get("merge", False))
            store.write(todos, merge)

        current = store.read()
        return ToolResult(
            success=True,
            output=store.format_display(),
        )

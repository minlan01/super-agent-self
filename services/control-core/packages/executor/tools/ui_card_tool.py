"""UI Card Tool — declarative cards rendered in the chat (D7).

BaiLongma Scene Protocol idea ("UI = f(scene)"), scaled to v1: the agent
emits a `ui.card` kernel event; the frontend renders it as a card in the
chat flow. Three kinds ship first: progress / info / choice.
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.kernel.event_bus import Event, EventType, get_event_bus
from packages.policy.unified_registry import tool_registry

_KINDS = ("progress", "info", "choice", "form")


@tool_registry.register(
    category="desktop",
    risk_level="low",
    emoji="🃏",
    params_schema={
        "type": "object",
        "required": ["kind", "title"],
        "properties": {
            "kind": {"type": "string", "enum": list(_KINDS)},
            "title": {"type": "string", "description": "Card title"},
            "text": {"type": "string", "description": "Body text (info)"},
            "value": {"type": "integer", "description": "Current value (progress)"},
            "max": {"type": "integer", "description": "Max value (progress)"},
            "choices": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Clickable options (choice) — clicking sends the text as a message",
            },
            "fields": {
                "type": "array",
                "description": "Form fields (form): [{name, label, type: text|number|date}]",
                "items": {"type": "object"},
            },
        },
    },
)
class UiCardTool(ToolBase):
    """Show a structured card in the chat (progress / info / choice / form)."""

    name = "ui.card"
    description = (
        "Show the user a structured card instead of plain text: "
        "kind=progress (title+value+max), kind=info (title+text), "
        "kind=choice (title+choices — user clicks one to continue), "
        "kind=form (title+fields — user fills values and submits)."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        kind = str(args.get("kind", "")).strip()
        title = str(args.get("title", "")).strip()
        if kind not in _KINDS:
            return ToolResult(success=False, error=f"kind must be one of {_KINDS}")
        if not title:
            return ToolResult(success=False, error="title is required")
        card: dict[str, Any] = {"kind": kind, "title": title[:120]}
        if kind == "progress":
            try:
                card["value"] = max(0, int(args.get("value", 0)))
                card["max"] = max(1, int(args.get("max", 100)))
            except (TypeError, ValueError):
                return ToolResult(success=False, error="progress needs integer value/max")
        elif kind == "info":
            card["text"] = str(args.get("text", ""))[:2000]
        elif kind == "choice":
            choices = [str(c)[:120] for c in (args.get("choices") or []) if str(c).strip()][:6]
            if not choices:
                return ToolResult(success=False, error="choice needs a non-empty choices list")
            card["choices"] = choices
        else:  # form
            fields = []
            for f in (args.get("fields") or []):
                if not isinstance(f, dict):
                    continue
                name = str(f.get("name") or f.get("label") or "").strip()
                if not name:
                    continue
                ftype = str(f.get("type") or "text")
                if ftype not in ("text", "number", "date"):
                    ftype = "text"
                fields.append({
                    "name": name[:40],
                    "label": str(f.get("label") or name)[:60],
                    "type": ftype,
                    "placeholder": str(f.get("placeholder") or "")[:60],
                })
            if not fields:
                return ToolResult(success=False, error="form needs a non-empty fields list")
            card["fields"] = fields[:8]

        try:
            get_event_bus().emit(Event(
                type=EventType.UI_CARD,
                session_id=getattr(context, "principal_id", "") or "default",
                data=card,
            ))
        except Exception as e:
            return ToolResult(success=False, error=f"card emit failed: {e}")
        return ToolResult(success=True, output=f"Card shown: {kind} — {title}")

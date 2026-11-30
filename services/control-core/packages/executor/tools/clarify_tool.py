"""Clarify Tool — Agent asks the user a clarifying question.

Adapted from Hermes clarify_tool. When the agent is uncertain about
a task, it can pause and ask the user before proceeding.
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="planning",
    risk_level="low",
    emoji="❓",
    params_schema={
        "type": "object",
        "required": ["question"],
        "properties": {
            "question": {
                "type": "string",
                "description": "The clarifying question to ask the user",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of choices for the user",
            },
        },
    },
)
class ClarifyTool(ToolBase):
    """Ask the user a clarifying question."""

    name = "clarify"
    description = (
        "Ask the user a clarifying question when the task is ambiguous. "
        "Provide 'question' and optional 'options' (list of choices). "
        "The user's answer will be provided in the next message."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        question = str(args.get("question", "")).strip()
        options = args.get("options", [])

        if not question:
            return ToolResult(success=False, error="Question is required")

        output = f"❓ {question}\n"

        if options and isinstance(options, list):
            output += "\nOptions:\n"
            for i, opt in enumerate(options, 1):
                output += f"  {i}. {opt}\n"
            output += "\n(Please reply with your choice or a custom answer)"

        return ToolResult(
            success=True,
            output=output,
        )

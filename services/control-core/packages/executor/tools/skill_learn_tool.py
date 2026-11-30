"""Skill Learn — Agent creates reusable skills from user workflows.

Adapted from Hermes learn_prompt. Builds a structured prompt for skill creation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_RULES = """Name: lowercase-hyphenated, max 64 chars.
Description: one sentence, max 60 chars, ends with period.
Version: 0.1.0. Category: productivity/development/data/creative/daily."""

_TEMPLATE = (
    "Create a reusable skill from this request: {req}\n\n"
    "Rules:\n{rules}\n\n"
    "Steps:\n"
    "1. Understand what workflow was described\n"
    "2. Write SKILL.md with proper frontmatter\n"
    "3. Include: what it does, when to use, step-by-step guide\n"
    "4. Use skill.save to persist"
)


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="🎯",
    params_schema={
        "type": "object",
        "required": ["request"],
        "properties": {
            "request": {"type": "string", "description": "What to learn"},
        },
    },
)
class SkillLearnTool(ToolBase):
    """Build a skill creation prompt from a workflow description."""

    name = "skill.learn"
    description = "Learn a reusable skill from a workflow description or conversation context."

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        import os

        request = str(args.get("request", "")).strip()
        if not request:
            return ToolResult(success=False, error="Request is required")

        data_dir = os.environ.get("ZCODE_DATA_DIR", "")
        if not data_dir:
            return ToolResult(success=False, error="ZCODE_DATA_DIR not set")

        skills_dir = Path(data_dir) / "skills"
        prompt = _TEMPLATE.format(req=request[:500], rules=_RULES)

        return ToolResult(
            success=True,
            output=prompt,
        )

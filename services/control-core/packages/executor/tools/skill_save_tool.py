"""Skill Save — persist a SKILL.md to the skills directory.

Companion to skill.learn. The agent calls this after authoring skill content.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9\-_]*$")


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="💾",
    params_schema={
        "type": "object",
        "required": ["name", "description", "content"],
        "properties": {
            "name": {
                "type": "string",
                "description": "Skill name (lowercase-hyphenated, e.g. 'write-weekly-report')",
            },
            "description": {
                "type": "string",
                "description": "One sentence, max 60 chars",
            },
            "content": {
                "type": "string",
                "description": "Skill body (markdown, without frontmatter)",
            },
            "category": {
                "type": "string",
                "enum": ["productivity", "development", "data", "creative", "daily", "system"],
                "description": "Skill category (default: productivity)",
            },
        },
    },
)
class SkillSaveTool(ToolBase):
    """Save a SKILL.md to the skills directory."""

    name = "skill.save"
    description = "Save a learned skill as SKILL.md for future automatic matching."

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        import os

        name = str(args.get("name", "")).strip().lower()
        description = str(args.get("description", "")).strip()
        content = str(args.get("content", "")).strip()
        category = str(args.get("category", "productivity")).strip()

        if not name or not description or not content:
            return ToolResult(success=False, error="name, description, and content are required")

        if not _SAFE_NAME.match(name):
            return ToolResult(
                success=False,
                error="Invalid name: use lowercase letters, digits, hyphens only",
            )

        if len(description) > 80:
            return ToolResult(
                success=False,
                error=f"Description too long ({len(description)} chars, max 80)",
            )

        data_dir = os.environ.get("ZCODE_DATA_DIR", "")
        if not data_dir:
            return ToolResult(success=False, error="ZCODE_DATA_DIR not set")

        # Determine category directory
        valid_categories = {"productivity", "development", "data", "creative", "daily", "system"}
        if category not in valid_categories:
            category = "productivity"

        skill_dir = Path(data_dir) / "skills" / category / name
        skill_dir.mkdir(parents=True, exist_ok=True)

        # Build full SKILL.md with frontmatter
        frontmatter = (
            "---\n"
            f"name: {name}\n"
            f"description: {description}\n"
            "version: 0.1.0\n"
            "author: superself-agent\n"
            "license: MIT\n"
            f"category: {category}\n"
            f"tags: [{category}]\n"
            "---\n\n"
        )

        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(frontmatter + content, encoding="utf-8")

        return ToolResult(
            success=True,
            output=f"Skill saved: {name} ({category})\nPath: {skill_md}",
        )

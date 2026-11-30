"""Context Recall — retrieve relevant memories and past conversation context.

Adapted from Hermes memory prefetch concept.
Injects relevant past context into the current conversation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="memory",
    risk_level="low",
    emoji="🧠",
    params_schema={
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {
                "type": "string",
                "description": "What to recall (e.g. 'user preferences', 'last task')",
            },
            "include_memory": {
                "type": "boolean",
                "description": "Include MEMORY.md long-term memory. Default true.",
            },
            "include_user": {
                "type": "boolean",
                "description": "Include USER.md user profile. Default true.",
            },
        },
    },
)
class ContextRecallTool(ToolBase):
    """Recall relevant context from memory layers."""

    name = "context.recall"
    description = (
        "Recall past context, user preferences, and relevant memories. "
        "Use this before starting a task to understand user history."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        import os

        query = str(args.get("query", "")).strip()
        include_memory = bool(args.get("include_memory", True))
        include_user = bool(args.get("include_user", True))

        if not query:
            return ToolResult(success=False, error="Query is required")

        data_dir = os.environ.get("ZCODE_DATA_DIR", "")
        if not data_dir:
            return ToolResult(success=False, error="ZCODE_DATA_DIR not set")

        memory_dir = Path(data_dir) / "memory"
        parts: list[str] = []

        # Read memory layers
        if include_memory and (memory_dir / "MEMORY.md").exists():
            content = (memory_dir / "MEMORY.md").read_text(encoding="utf-8")
            # Find relevant sections (simple keyword matching)
            relevant = self._find_relevant(content, query)
            if relevant:
                parts.append(f"[Long-term Memory]\n{relevant}")

        if include_user and (memory_dir / "USER.md").exists():
            content = (memory_dir / "USER.md").read_text(encoding="utf-8")
            relevant = self._find_relevant(content, query)
            if relevant:
                parts.append(f"[User Profile]\n{relevant}")

        # Read recent context
        ctx_file = memory_dir / "CONTEXT.md"
        if ctx_file.exists():
            content = ctx_file.read_text(encoding="utf-8")
            # Get the last N lines (most recent)
            lines = content.strip().split("\n")
            recent = "\n".join(lines[-30:])  # Last 30 lines
            if recent.strip():
                parts.append(f"[Recent Context]\n{recent}")

        if not parts:
            return ToolResult(
                success=True,
                output=f"No relevant context found for '{query}'.",
            )

        return ToolResult(
            success=True,
            output="\n\n".join(parts),
        )

    @staticmethod
    def _find_relevant(content: str, query: str, max_chars: int = 2000) -> str:
        """Find sections relevant to the query using simple keyword matching."""
        query_words = {w.lower() for w in query.split() if len(w) > 2}
        if not query_words:
            return content[:max_chars]

        # Split into paragraphs
        paragraphs = content.split("\n\n")
        scored: list[tuple[float, str]] = []

        for para in paragraphs:
            para_lower = para.lower()
            score = sum(1 for w in query_words if w in para_lower)
            if score > 0:
                scored.append((score, para))

        if not scored:
            return ""

        scored.sort(key=lambda x: x[0], reverse=True)
        result = "\n\n".join(p for _, p in scored)
        return result[:max_chars]

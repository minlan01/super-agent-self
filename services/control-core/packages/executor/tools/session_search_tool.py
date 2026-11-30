"""Session Search Tool — full-text search over past conversation messages.

Adapted from Hermes Agent's session_search_tool.py (MIT license). The LLM
uses this to recall details that context compression dropped, or that the
user references from earlier sessions ("like I said before...").

Backed by ConversationRepository.search_messages (SQL LIKE, SQLite-safe).
"""

from __future__ import annotations

from typing import Any

from packages.db.repositories.conversation_repo import ConversationRepository
from packages.db.session import run_async
from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="memory",
    risk_level="low",
    emoji="🔎",
    params_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keywords to search for in past messages",
            },
            "limit": {
                "type": "integer",
                "description": "Max results (default 10, max 50)",
            },
        },
        "required": ["query"],
    },
)
class SessionSearchTool(ToolBase):
    """Search past conversation history for details the context may have lost."""

    name = "session_search"
    description = (
        "Full-text search over past conversation messages (yours and the "
        "assistant's). Use when the user refers to earlier discussions, or "
        "when compressed context is missing details you need."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(success=False, error="query is required")

        try:
            limit = max(1, min(int(args.get("limit", 10)), 50))
        except (TypeError, ValueError):
            limit = 10

        user_id = getattr(context, "principal_id", None) or None
        try:
            results = await run_async(
                ConversationRepository.search_messages,
                query,
                limit=limit,
                user_id=user_id,
            )
        except Exception as e:
            return ToolResult(success=False, error=f"search failed: {e}")

        if not results:
            return ToolResult(
                success=True,
                output=f"No past messages matched '{query}'.",
            )

        lines = [f"Found {len(results)} matching message(s), newest first:"]
        for r in results:
            ts = (r.get("created_at") or "")[:16].replace("T", " ")
            role = r.get("role", "?")
            title = r.get("conversation_title") or "untitled"
            snippet = (r.get("content") or "").replace("\n", " ")[:200]
            lines.append(f"- [{ts}] {role} in '{title}': {snippet}")
        return ToolResult(success=True, output="\n".join(lines))

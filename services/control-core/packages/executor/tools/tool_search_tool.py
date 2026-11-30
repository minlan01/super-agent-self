"""Tool Search — let the Agent discover available tools by keyword.

Adapted from Hermes Agent's tool_search.py.
Instead of loading all 37+ tool schemas into the system prompt (which
wastes tokens), the Agent searches for relevant tools on demand.
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="🔍",
    params_schema={
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keyword (e.g. 'file write', 'browser', 'code execute')",
            },
            "limit": {
                "type": "integer",
                "description": "Max results (default 5)",
                "minimum": 1,
                "maximum": 20,
            },
        },
    },
)
class ToolSearchTool(ToolBase):
    """Search for available tools by keyword."""

    name = "tool.search"
    description = (
        "Search available tools by keyword. Returns tool name, description, "
        "category, and risk level. Use this to find the right tool before "
        "calling it."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        query = args.get("query", "").lower().strip()
        limit = int(args.get("limit", 5))

        if not query:
            return ToolResult(success=False, error="Search query is required")

        # Get all registered tools
        all_tools = tool_registry.get_all_tools()

        # Score each tool against the query
        scored: list[tuple[float, dict]] = []
        for tool in all_tools:
            info = tool if isinstance(tool, dict) else {}
            name = str(info.get("name", ""))
            desc = str(info.get("description", ""))
            category = str(info.get("category", ""))

            score = 0.0
            if query in name.lower():
                score += 10.0
            if query in desc.lower():
                score += 5.0
            if query in category.lower():
                score += 3.0

            # Split query into words for partial matching
            for word in query.split():
                if len(word) > 2:
                    if word in name.lower():
                        score += 3.0
                    if word in desc.lower():
                        score += 1.5

            if score > 0:
                scored.append((score, {
                    "name": name,
                    "description": desc[:120],
                    "category": category,
                    "risk_level": info.get("risk_level", "low"),
                    "emoji": info.get("emoji", ""),
                }))

        scored.sort(key=lambda x: x[0], reverse=True)
        results = [t for _, t in scored[:limit]]

        if not results:
            return ToolResult(
                success=True,
                output=f"No tools found matching '{query}'. Try different keywords.",
            )

        lines = [f"Found {len(results)} tools for '{query}':"]
        for t in results:
            lines.append(f"  {t['emoji']} {t['name']} ({t['category']}, risk:{t['risk_level']})")
            lines.append(f"     {t['description']}")

        return ToolResult(success=True, output="\n".join(lines))

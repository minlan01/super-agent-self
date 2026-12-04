"""Tool Search — let the Agent discover available tools by keyword.

Adapted from Hermes Agent's tool_search.py.
Instead of loading all 37+ tool schemas into the system prompt (which
wastes tokens), the Agent searches for relevant tools on demand.
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _extract_params(info: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(param names, required names) — same names the planner listing shows."""
    schema = info.get("params_schema") or info.get("params") or {}
    if not isinstance(schema, dict):
        return [], []
    properties = schema.get("properties")
    if isinstance(properties, dict):  # full JSON schema shape
        return list(properties.keys()), list(schema.get("required", []) or [])
    # summary shape: "params" is already the properties mapping
    return list(schema.keys()), list(info.get("required_params", []) or [])


def search_tools(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Score registered tools against *query*; return the top matches.

    Each hit carries ``params`` (property names) and ``required`` so the
    caller knows how to invoke the tool without loading full schemas.
    """
    q = query.lower().strip()
    all_tools = tool_registry.get_tools_summary()

    # Score each tool against the query
    scored: list[tuple[float, dict]] = []
    for tool in all_tools:
        info = tool if isinstance(tool, dict) else {}
        name = str(info.get("name", ""))
        desc = str(info.get("description", ""))
        category = str(info.get("category", ""))

        score = 0.0
        if q in name.lower():
            score += 10.0
        if q in desc.lower():
            score += 5.0
        if q in category.lower():
            score += 3.0

        # Split query into words for partial matching
        for word in q.split():
            if len(word) > 2:
                if word in name.lower():
                    score += 3.0
                if word in desc.lower():
                    score += 1.5

        if score > 0:
            params, required = _extract_params(info)
            scored.append((score, {
                "name": name,
                "description": desc[:120],
                "category": category,
                "risk_level": info.get("risk_level", "low"),
                "emoji": info.get("emoji", ""),
                "params": params,
                "required": required,
            }))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [t for _, t in scored[:limit]]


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
        q = str(args.get("query", "")).lower().strip()
        limit = int(args.get("limit", 5))

        if not q:
            return ToolResult(success=False, error="Search query is required")

        results = search_tools(q, limit)

        if not results:
            return ToolResult(
                success=True,
                output=f"No tools found matching '{q}'. Try different keywords.",
            )

        lines = [f"Found {len(results)} tools for '{q}':"]
        for t in results:
            lines.append(f"  {t['emoji']} {t['name']} ({t['category']}, risk:{t['risk_level']})")
            lines.append(f"     {t['description']}")
            if t["params"]:
                detail = f"params: {', '.join(t['params'])}"
                if t["required"]:
                    detail += f" | required: {', '.join(t['required'])}"
                lines.append(f"     {detail}")

        return ToolResult(success=True, output="\n".join(lines))

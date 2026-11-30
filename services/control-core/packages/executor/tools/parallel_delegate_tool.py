"""Parallel Delegate — run multiple sub-agents concurrently.

Adapted from Hermes async_delegation concept.
The parent agent dispatches multiple sub-tasks that run in parallel,
collecting results when all complete.
"""

from __future__ import annotations

import asyncio
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


async def _run_single_subtask(
    task_id: int,
    goal: str,
    context_hint: str,
) -> dict[str, Any]:
    """Run a single subtask. Currently uses LLM if available, falls back to tool chain."""
    result = {
        "task_id": task_id,
        "goal": goal,
        "status": "completed",
        "output": "",
        "error": None,
    }

    try:
        # Try to use the LLM for the subtask
        from packages.llm_gateway.base import LLMMessage
        from packages.llm_gateway.provider_router import ProviderRouter

        router = ProviderRouter()
        messages = [
            LLMMessage(
                role="system",
                content="You are a sub-agent. Complete the task concisely. Output the result directly.",
            ),
            LLMMessage(role="user", content=f"Task: {goal}\nContext: {context_hint}"),
        ]

        response = await router.generate(messages, chain="default")
        result["output"] = response.content.strip()
    except Exception as e:
        # Fallback: just record the task
        result["status"] = "failed"
        result["error"] = str(e)
        result["output"] = f"Subtask could not complete: {goal}"

    return result


@tool_registry.register(
    category="agent",
    risk_level="medium",
    emoji="🤖",
    params_schema={
        "type": "object",
        "required": ["subtasks"],
        "properties": {
            "subtasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "goal": {"type": "string", "description": "Subtask goal"},
                        "context": {"type": "string", "description": "Additional context"},
                    },
                    "required": ["goal"],
                },
                "description": "List of subtasks to run in parallel (max 5)",
            },
            "wait_all": {
                "type": "boolean",
                "description": "If true, wait for all to complete. Default true.",
            },
        },
    },
)
class ParallelDelegateTool(ToolBase):
    """Dispatch multiple sub-agents to run concurrently."""

    name = "delegate.parallel"
    description = (
        "Run multiple sub-tasks in parallel. Each subtask gets its own LLM "
        "call with isolated context. Returns all results when complete. "
        "Use for independent work like 'search A, search B, search C'."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        subtasks = args.get("subtasks", [])
        wait_all = bool(args.get("wait_all", True))

        if not subtasks:
            return ToolResult(success=False, error="No subtasks provided")

        if len(subtasks) > 5:
            subtasks = subtasks[:5]

        # Create asyncio tasks for each subtask
        coroutines = []
        for i, st in enumerate(subtasks):
            goal = str(st.get("goal", ""))
            ctx_hint = str(st.get("context", ""))
            if goal:
                coroutines.append(_run_single_subtask(i + 1, goal, ctx_hint))

        if not coroutines:
            return ToolResult(success=False, error="No valid subtasks")

        # Run in parallel
        results = await asyncio.gather(*coroutines, return_exceptions=True)

        # Format results
        lines = [f"Completed {len(results)} parallel subtasks:\n"]
        for r in results:
            if isinstance(r, Exception):
                lines.append(f"  ❌ Task failed: {str(r)[:100]}")
            elif isinstance(r, dict):
                status_icon = "✅" if r["status"] == "completed" else "❌"
                lines.append(f"  {status_icon} Task {r['task_id']}: {r['goal'][:60]}")
                if r.get("output"):
                    lines.append(f"     Result: {r['output'][:200]}")
                if r.get("error"):
                    lines.append(f"     Error: {r['error'][:100]}")

        return ToolResult(success=True, output="\n".join(lines))

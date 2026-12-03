"""Tool Router — dynamic tool registration, routing, and parallel execution.

Inspired by Codex's ToolRouter and tool registry patterns.
Replaces static tool registration with runtime discovery,
platform-aware loading, and parallel execution support.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

import structlog

from packages.kernel.platform import Platform
from packages.kernel.turn import Turn, TurnContext

logger = structlog.get_logger(__name__)


@dataclass
class ToolSpec:
    """Specification for a registered tool."""

    name: str
    description: str
    category: str = "general"
    risk_level: str = "low"  # low | medium | high | critical
    platforms: list[str] = field(default_factory=lambda: ["windows", "linux", "macos"])
    parameters: dict = field(default_factory=dict)  # JSON Schema
    handler: Callable[..., Coroutine] | None = None
    parallel_safe: bool = True  # Can run alongside other tools
    timeout: int = 30  # seconds

    def available_on(self, platform: str) -> bool:
        return platform in self.platforms

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "risk_level": self.risk_level,
            "platforms": self.platforms,
            "parallel_safe": self.parallel_safe,
        }


@dataclass
class StepSpec:
    """A planned step that uses a tool."""

    step_id: int
    tool_name: str
    args: dict[str, Any]
    reasoning: str = ""


@dataclass
class ExecutionResult:
    """Result from executing one or more tool steps."""

    step_id: int
    tool_name: str
    success: bool
    output: Any = None
    error: str | None = None
    duration_ms: float = 0
    artifacts: list[str] = field(default_factory=list)


class ApprovalNeeded(Exception):
    """Raised when a tool call requires user approval."""

    def __init__(self, step: StepSpec, risk_level: str):
        self.step = step
        self.risk_level = risk_level
        super().__init__(f"Approval needed for {step.tool_name} (risk: {risk_level})")


class ToolRouter:
    """Dynamic tool routing with platform awareness and parallel execution."""

    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}
        self._categories: dict[str, list[str]] = {}

    # ── Registration ──────────────────────────────────────────────

    def register(self, spec: ToolSpec) -> bool:
        """Register a tool. Returns False if name already taken."""
        if spec.name in self._tools:
            logger.warning("Tool already registered", name=spec.name)
            return False

        self._tools[spec.name] = spec

        if spec.category not in self._categories:
            self._categories[spec.category] = []
        self._categories[spec.category].append(spec.name)

        logger.info(
            "Tool registered",
            name=spec.name,
            category=spec.category,
            platforms=spec.platforms,
        )
        return True

    def unregister(self, name: str) -> bool:
        """Remove a tool from the registry."""
        if name not in self._tools:
            return False
        spec = self._tools.pop(name)
        if spec.category in self._categories:
            self._categories[spec.category] = [
                n for n in self._categories[spec.category] if n != name
            ]
        return True

    # ── Discovery ────────────────────────────────────────────────

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def get_all(self, platform: str | None = None) -> list[ToolSpec]:
        """Get all tools, optionally filtered by platform."""
        tools = list(self._tools.values())
        if platform:
            tools = [t for t in tools if t.available_on(platform)]
        return tools

    def get_by_category(self, category: str, platform: str | None = None) -> list[ToolSpec]:
        names = self._categories.get(category, [])
        tools = [self._tools[n] for n in names if n in self._tools]
        if platform:
            tools = [t for t in tools if t.available_on(platform)]
        return tools

    def get_categories(self) -> dict[str, int]:
        """Get category summary with tool counts."""
        return {cat: len(tools) for cat, tools in self._categories.items()}

    def suggest(self, query: str, platform: str | None = None, limit: int = 5) -> list[ToolSpec]:
        """Suggest tools based on a query string."""
        query_lower = query.lower()
        scored: list[tuple[float, ToolSpec]] = []

        for tool in self._tools.values():
            if platform and not tool.available_on(platform):
                continue
            score = 0.0
            if tool.name.lower() in query_lower:
                score += 10
            if tool.description.lower() in query_lower:
                score += 5
            for word in query_lower.split():
                if word in tool.name.lower() or word in tool.description.lower():
                    score += 2
            if tool.category.lower() in query_lower:
                score += 3
            if score > 0:
                scored.append((score, tool))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [tool for _, tool in scored[:limit]]

    # ── Validation ───────────────────────────────────────────────

    def validate_args(self, tool_name: str, args: dict) -> tuple[bool, str]:
        """Validate tool arguments against the tool's schema."""
        tool = self._tools.get(tool_name)
        if not tool:
            return False, f"Unknown tool: {tool_name}"

        schema = tool.parameters
        if not schema:
            return True, ""

        # Check required fields
        required = schema.get("required", [])
        for field_name in required:
            if field_name not in args:
                return False, f"Missing required parameter: {field_name}"

        # Check parameter types (simplified)
        properties = schema.get("properties", {})
        for param_name, param_spec in properties.items():
            if param_name in args:
                expected_type = param_spec.get("type")
                if expected_type == "string" and not isinstance(args[param_name], str):
                    return False, f"Parameter '{param_name}' must be a string"
                elif expected_type == "array" and not isinstance(args[param_name], list):
                    return False, f"Parameter '{param_name}' must be an array"
                elif expected_type == "object" and not isinstance(args[param_name], dict):
                    return False, f"Parameter '{param_name}' must be an object"
                elif expected_type == "integer" and not isinstance(args[param_name], int):
                    return False, f"Parameter '{param_name}' must be an integer"
                elif expected_type == "boolean" and not isinstance(args[param_name], bool):
                    return False, f"Parameter '{param_name}' must be a boolean"

        return True, ""

    # ── Execution ────────────────────────────────────────────────

    async def execute_step(
        self,
        step: StepSpec,
        context: TurnContext,
        policy_check: Callable[[str, dict], Coroutine[Any, Any, tuple[bool, str]]] | None = None,
    ) -> ExecutionResult:
        """Execute a single tool step."""
        start = time.monotonic()

        tool = self._tools.get(step.tool_name)
        if not tool:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error=f"Tool not found: {step.tool_name}",
            )

        # Platform check
        if not tool.available_on(context.platform):
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error=f"Tool not available on {context.platform}",
            )

        # Validate args
        valid, err = self.validate_args(step.tool_name, step.args)
        if not valid:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error=err,
            )

        # Policy check is mandatory: a missing callback must never mean "allowed".
        if policy_check is None:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error="Policy check required but not provided",
            )
        allowed, reason = await policy_check(step.tool_name, step.args)
        if not allowed:
                return ExecutionResult(
                    step_id=step.step_id,
                    tool_name=step.tool_name,
                    success=False,
                    error=f"Policy denied: {reason}",
                )

        # Execute
        if tool.handler is None:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error="Tool has no handler",
            )

        try:
            result = await asyncio.wait_for(
                tool.handler(step.args, context),
                timeout=tool.timeout,
            )
            duration = (time.monotonic() - start) * 1000
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=True,
                output=result,
                duration_ms=duration,
            )
        except asyncio.TimeoutError:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error=f"Tool timed out after {tool.timeout}s",
                duration_ms=(time.monotonic() - start) * 1000,
            )
        except ApprovalNeeded:
            raise  # Re-raise for caller to handle
        except Exception as e:
            return ExecutionResult(
                step_id=step.step_id,
                tool_name=step.tool_name,
                success=False,
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000,
            )

    async def execute_steps(
        self,
        steps: list[StepSpec],
        context: TurnContext,
        parallel: bool = True,
        policy_check: Callable | None = None,
    ) -> list[ExecutionResult]:
        """Execute multiple tool steps, optionally in parallel.

        policy_check is required; None rejects every step.
        """
        if not steps:
            return []

        if not parallel:
            # Sequential execution
            results = []
            for step in steps:
                result = await self.execute_step(step, context, policy_check)
                results.append(result)
            return results

        # Parallel execution: group by parallel_safe
        parallel_steps = [s for s in steps if self._is_parallel_safe(s)]
        sequential_steps = [s for s in steps if not self._is_parallel_safe(s)]

        # Execute parallel steps concurrently
        tasks = [
            self.execute_step(step, context, policy_check)
            for step in parallel_steps
        ]
        parallel_results = await asyncio.gather(*tasks, return_exceptions=True)

        # Convert exceptions to error results
        results: list[ExecutionResult] = []
        for i, result in enumerate(parallel_results):
            if isinstance(result, Exception):
                results.append(ExecutionResult(
                    step_id=parallel_steps[i].step_id,
                    tool_name=parallel_steps[i].tool_name,
                    success=False,
                    error=str(result),
                ))
            else:
                results.append(result)

        # Execute sequential steps in order
        for step in sequential_steps:
            result = await self.execute_step(step, context, policy_check)
            results.append(result)

        # Sort by step_id to maintain plan order
        results.sort(key=lambda r: r.step_id)
        return results

    def _is_parallel_safe(self, step: StepSpec) -> bool:
        tool = self._tools.get(step.tool_name)
        return tool.parallel_safe if tool else True

    # ── Stats ────────────────────────────────────────────────────

    def stats(self) -> dict:
        platform = Platform.name()
        return {
            "total_tools": len(self._tools),
            "categories": self.get_categories(),
            "platform": platform,
            "available_on_platform": len([
                t for t in self._tools.values() if t.available_on(platform)
            ]),
        }


# Singleton
_tool_router: ToolRouter | None = None


def get_tool_router() -> ToolRouter:
    """Get or create the global ToolRouter instance."""
    global _tool_router
    if _tool_router is None:
        _tool_router = ToolRouter()
    return _tool_router

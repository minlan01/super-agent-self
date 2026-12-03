"""Tests for ToolRouter policy gating: a missing policy check must fail closed."""

import asyncio

from packages.kernel.tool_router import StepSpec, ToolRouter, ToolSpec
from packages.kernel.turn import TurnContext


def _make_router_with_recording_handler():
    """Router with one registered tool whose handler records every call."""
    router = ToolRouter()
    calls = []

    async def handler(args, context):
        calls.append(args)
        return "ok"

    router.register(ToolSpec(name="echo", description="Echo tool", handler=handler))
    return router, calls


def test_execute_step_without_policy_check_rejects():
    router, calls = _make_router_with_recording_handler()
    step = StepSpec(step_id=1, tool_name="echo", args={})

    result = asyncio.run(router.execute_step(step, TurnContext(), policy_check=None))

    assert result.success is False
    assert "Policy check required" in result.error
    assert calls == []


def test_execute_step_with_allowed_policy_runs_handler():
    router, calls = _make_router_with_recording_handler()
    step = StepSpec(step_id=1, tool_name="echo", args={})

    async def allow(tool_name, args):
        return True, ""

    result = asyncio.run(router.execute_step(step, TurnContext(), policy_check=allow))

    assert result.success is True
    assert calls == [{}]


def test_execute_step_with_denied_policy_skips_handler():
    router, calls = _make_router_with_recording_handler()
    step = StepSpec(step_id=1, tool_name="echo", args={})

    async def deny(tool_name, args):
        return False, "denied"

    result = asyncio.run(router.execute_step(step, TurnContext(), policy_check=deny))

    assert result.success is False
    assert "Policy denied" in result.error
    assert calls == []


def test_execute_steps_without_policy_check_rejects_every_step():
    router, calls = _make_router_with_recording_handler()
    steps = [
        StepSpec(step_id=1, tool_name="echo", args={}),
        StepSpec(step_id=2, tool_name="echo", args={}),
    ]

    results = asyncio.run(router.execute_steps(steps, TurnContext(), policy_check=None))

    assert len(results) == 2
    assert all(r.success is False for r in results)
    assert all("Policy check required" in r.error for r in results)
    assert calls == []

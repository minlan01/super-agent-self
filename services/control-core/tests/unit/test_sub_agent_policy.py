"""Tests for SubAgentRunner policy gating and parent-context inheritance."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from packages.executor.tools.base import ExecutionContext
from packages.executor.tools.delegate_tool import SubAgentRunner


class RecordingTool:
    """Fake tool that records the execution contexts it receives."""

    def __init__(self):
        self.contexts = []

    async def execute(self, args, context):
        self.contexts.append(context)
        return SimpleNamespace(success=True, output={"data": "ok"}, error=None)


class FakePolicyEngine:
    """Fake PolicyEngine returning a canned result (or raising)."""

    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def check(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return self.result


class MinimalParent:
    """Parent context lacking tenant identity attributes."""

    def __init__(self, root):
        self.edition = "enterprise"
        self.workspace_root = str(root)
        self.screenshots_dir = str(root)
        self.outputs_dir = str(root)


def _allow():
    return SimpleNamespace(allowed=True, requires_approval=False, reason=None)


def _make_planner():
    plan = SimpleNamespace(steps=[
        SimpleNamespace(step_id=1, tool_name="file.read", args={"path": "a.txt"}),
    ])

    async def _plan(goal, edition):
        return plan

    planner = SimpleNamespace()
    planner.plan = _plan
    return planner


def _make_parent(tmp_path, **extra):
    return ExecutionContext(
        task_id="t1",
        step_id="s1",
        edition="enterprise",
        workspace_root=str(tmp_path),
        **extra,
    )


async def _run(runner, parent, tool):
    with patch("packages.policy.unified_registry.tool_registry") as mock_registry:
        mock_registry.get_tool_instance.return_value = tool
        return await runner.run("goal", parent)


# ── Policy gate ─────────────────────────────────────────────────────────────


class TestPolicyGate:
    @pytest.mark.asyncio
    async def test_allowed_executes_and_inherits_context(self, tmp_path):
        parent = _make_parent(tmp_path, tenant_id="acme", principal_id="u1", workspace_id="w1")
        engine = FakePolicyEngine(result=_allow())
        tool = RecordingTool()
        runner = SubAgentRunner(_make_planner(), SimpleNamespace(), policy_engine=engine)

        result = await _run(runner, parent, tool)

        assert result["success"]
        assert len(tool.contexts) == 1
        sub = tool.contexts[0]
        assert sub.tenant_id == "acme"
        assert sub.principal_id == "u1"
        assert sub.workspace_id == "w1"
        assert sub.task_id.startswith("sub-")
        assert engine.calls[0]["tool_name"] == "file.read"
        assert engine.calls[0]["tenant_id"] == "acme"

    @pytest.mark.asyncio
    async def test_denied_blocks_without_execution(self, tmp_path):
        denied = SimpleNamespace(allowed=False, requires_approval=False, reason="forbidden")
        tool = RecordingTool()
        runner = SubAgentRunner(
            _make_planner(), SimpleNamespace(),
            policy_engine=FakePolicyEngine(result=denied),
        )

        result = await _run(runner, _make_parent(tmp_path), tool)

        step = result["results"][0]
        assert step["status"] == "blocked"
        assert "forbidden" in step["reason"]
        assert tool.contexts == []

    @pytest.mark.asyncio
    async def test_requires_approval_blocks(self, tmp_path):
        approval = SimpleNamespace(allowed=True, requires_approval=True, reason=None)
        tool = RecordingTool()
        runner = SubAgentRunner(
            _make_planner(), SimpleNamespace(),
            policy_engine=FakePolicyEngine(result=approval),
        )

        result = await _run(runner, _make_parent(tmp_path), tool)

        step = result["results"][0]
        assert step["status"] == "blocked"
        assert "approval" in step["reason"]
        assert tool.contexts == []

    @pytest.mark.asyncio
    async def test_requires_approval_denied_result_blocks(self, tmp_path):
        # Real PolicyEngine form: approval requirement denies (allowed=False,
        # see packages/policy/policy_engine.py).
        approval = SimpleNamespace(allowed=False, reason="requires approval", requires_approval=True)
        tool = RecordingTool()
        runner = SubAgentRunner(
            _make_planner(), SimpleNamespace(),
            policy_engine=FakePolicyEngine(result=approval),
        )

        result = await _run(runner, _make_parent(tmp_path), tool)

        step = result["results"][0]
        assert step["status"] == "blocked"
        assert "requires approval" in step["reason"]
        assert tool.contexts == []

    @pytest.mark.asyncio
    async def test_missing_engine_fails_closed(self, tmp_path):
        tool = RecordingTool()
        runner = SubAgentRunner(_make_planner(), SimpleNamespace())

        result = await _run(runner, _make_parent(tmp_path), tool)

        step = result["results"][0]
        assert step["status"] == "blocked"
        assert "not configured" in step["reason"]
        assert tool.contexts == []

    @pytest.mark.asyncio
    async def test_policy_check_error_blocks(self, tmp_path):
        tool = RecordingTool()
        runner = SubAgentRunner(
            _make_planner(), SimpleNamespace(),
            policy_engine=FakePolicyEngine(exc=RuntimeError("boom")),
        )

        result = await _run(runner, _make_parent(tmp_path), tool)

        step = result["results"][0]
        assert step["status"] == "blocked"
        assert "policy check error" in step["reason"]
        assert tool.contexts == []


# ── Parent-context inheritance ──────────────────────────────────────────────


class TestContextInheritance:
    @pytest.mark.asyncio
    async def test_parent_without_tenant_id_defaults(self, tmp_path):
        tool = RecordingTool()
        runner = SubAgentRunner(
            _make_planner(), SimpleNamespace(),
            policy_engine=FakePolicyEngine(result=_allow()),
        )

        result = await _run(runner, MinimalParent(tmp_path), tool)

        assert result["success"]
        assert tool.contexts[0].tenant_id == "default"
        assert tool.contexts[0].principal_id is None
        assert tool.contexts[0].workspace_id is None


# ── Wiring ──────────────────────────────────────────────────────────────────


def test_wiring_injects_policy_engine():
    """get_orchestrator must pass its policy engine into SubAgentRunner.

    Building the real orchestrator needs runtime deps (DB, provider
    router), so assert the wiring line in the source instead.
    """
    src = (
        Path(__file__).resolve().parents[2] / "apps" / "api_server" / "dependencies.py"
    ).read_text(encoding="utf-8")
    wiring_line = next(
        line for line in src.splitlines() if "SubAgentRunner(" in line
    )
    assert "policy_engine=" in wiring_line

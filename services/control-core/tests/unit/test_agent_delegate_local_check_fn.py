"""Tests for agent.delegate_local check_fn — parameter shape + CLI whitelist."""

import os

os.environ["TESTING"] = "1"

import pytest

from packages.executor.tools.base import ExecutionContext
from packages.executor.tools.capability_tools import (
    _AGENT_COMMANDS,
    LocalAgentDelegateTool,
    _delegate_local_check_fn,
)
from packages.policy.unified_registry import tool_registry


@pytest.mark.unit
class TestDelegateLocalCheckFn:
    def test_check_fn_registered(self):
        entry = tool_registry.get_tool("agent.delegate_local")
        assert entry is not None
        assert entry.check_fn is _delegate_local_check_fn

    def test_schema_required_matches_discovery_mode(self):
        # the router enforces schema ``required`` before dispatch — listing
        # ``task`` there would kill the documented discovery mode in
        # production (agent missing/""/list/"?" never reads a task)
        entry = tool_registry.get_tool("agent.delegate_local")
        assert entry.params_schema["required"] == ["agent"]

    @pytest.mark.parametrize("agent", sorted(_AGENT_COMMANDS))
    def test_every_whitelisted_agent_passes(self, agent):
        # the check must reuse _AGENT_COMMANDS itself — a new agent added
        # there must keep passing without touching this test
        ok, why = _delegate_local_check_fn({"agent": agent, "task": "do it"})
        assert ok is True, why

    @pytest.mark.parametrize(
        "args",
        [
            {"agent": "Claude", "task": "x"},  # execute() strips + lowercases
            {"agent": "list"},  # documented discovery mode, no task needed
            {"agent": "", "task": ""},
            {"agent": "?"},
            {"agent": "codex", "task": "x", "timeout": 300},
            {"agent": "gemini", "task": "x", "timeout": 10},
            {"agent": "aider", "task": "x", "timeout": 900},
            {"agent": "codex", "task": "a" * 8000},
        ],
    )
    def test_valid_args_pass(self, args):
        ok, why = _delegate_local_check_fn(args)
        assert ok is True, why

    def test_missing_agent_passes_discovery(self):
        # a missing agent key defaults to "" in execute() — the check must
        # match that default so the documented discovery mode still works
        ok, why = _delegate_local_check_fn({})
        assert ok is True, why

    def test_unknown_agent_rejected(self):
        ok, why = _delegate_local_check_fn({"agent": "powershell", "task": "x"})
        assert ok is False
        assert "not a known local agent" in why
        assert "claude" in why  # allowed names come from the shared constant

    @pytest.mark.parametrize("agent", [123, None, ["claude"]])
    def test_non_string_agent_rejected(self, agent):
        ok, why = _delegate_local_check_fn({"agent": agent, "task": "x"})
        assert ok is False
        assert "agent must be a string" in why

    def test_missing_task_rejected(self):
        # a missing task reads as None — same message shape as software.install
        ok, why = _delegate_local_check_fn({"agent": "claude"})
        assert ok is False
        assert "task must be a string" in why

    def test_whitespace_task_rejected(self):
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": "   "})
        assert ok is False
        assert "task is required" in why

    @pytest.mark.parametrize("task", [42, None, ["fix"]])
    def test_non_string_task_rejected(self, task):
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": task})
        assert ok is False
        assert "task must be a string" in why

    def test_too_long_task_rejected(self):
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": "a" * 8001})
        assert ok is False
        assert "too long" in why

    def test_nul_in_task_rejected(self):
        # a NUL byte in task flows into the subprocess argv — Windows
        # silently truncates the command line at NUL, POSIX raises an
        # uncaught ValueError — rejected here instead
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": "fix\x00it"})
        assert ok is False
        assert "task must not contain NUL" in why

    @pytest.mark.parametrize("task", ["--yes-always please", "-p something"])
    def test_leading_option_task_rejected(self, task):
        # task becomes the final argv element: a first word shaped like a CLI
        # option would be consumed by the delegate's own flag parser
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": task})
        assert ok is False
        assert "task must not start with a command-line option" in why

    def test_markdown_list_style_task_passes(self):
        # only a dash IMMEDIATELY followed by a letter reads as an option —
        # "- do X" (dash + space) is a plain Markdown-style prompt
        ok, why = _delegate_local_check_fn({"agent": "claude", "task": "- do X"})
        assert ok is True, why

    def test_null_timeout_rejected(self):
        # an explicit timeout: None must be rejected — defense in depth:
        # execute() now tolerates None (falls back to the default), but the
        # check still rejects it by type so the schema contract stays integer
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": None}
        )
        assert ok is False
        assert "timeout must be an integer" in why

    def test_string_timeout_rejected(self):
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": "300"}
        )
        assert ok is False
        assert "timeout must be an integer" in why

    def test_bool_timeout_rejected(self):
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": True}
        )
        assert ok is False
        assert "timeout must be an integer" in why

    def test_float_timeout_rejected(self):
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": 12.5}
        )
        assert ok is False
        assert "timeout must be an integer" in why

    def test_timeout_below_range_rejected(self):
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": 9}
        )
        assert ok is False
        assert "between 10 and 900" in why

    def test_timeout_above_range_rejected(self):
        ok, why = _delegate_local_check_fn(
            {"agent": "claude", "task": "x", "timeout": 901}
        )
        assert ok is False
        assert "between 10 and 900" in why


@pytest.mark.unit
class TestDelegateLocalExecuteGuards:
    """Defense in depth: execute() re-enforces what check_fn rejects — a
    caller that bypasses the policy gate must not reach
    create_subprocess_exec with a NUL byte or an option-shaped task."""

    @staticmethod
    def _forbid_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("subprocess must not be started for a rejected task")

    @pytest.mark.asyncio
    async def test_execute_rejects_nul_without_spawning(self, monkeypatch):
        monkeypatch.setattr("asyncio.create_subprocess_exec", self._forbid_spawn)
        result = await LocalAgentDelegateTool().execute(
            {"agent": "claude", "task": "fix\x00it"},
            ExecutionContext(task_id="t", step_id="s"),
        )
        assert result.success is False
        assert result.error == "task must not contain NUL"

    @pytest.mark.asyncio
    async def test_execute_rejects_leading_option_without_spawning(self, monkeypatch):
        monkeypatch.setattr("asyncio.create_subprocess_exec", self._forbid_spawn)
        result = await LocalAgentDelegateTool().execute(
            {"agent": "claude", "task": "--yolo do it"},
            ExecutionContext(task_id="t", step_id="s"),
        )
        assert result.success is False
        assert result.error == "task must not start with a command-line option"

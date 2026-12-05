"""Tests for agent.delegate_local check_fn — parameter shape + CLI whitelist."""

import os

os.environ["TESTING"] = "1"

import pytest

from packages.executor.tools.capability_tools import (
    _AGENT_COMMANDS,
    _delegate_local_check_fn,
)
from packages.policy.unified_registry import tool_registry


@pytest.mark.unit
class TestDelegateLocalCheckFn:
    def test_check_fn_registered(self):
        entry = tool_registry.get_tool("agent.delegate_local")
        assert entry is not None
        assert entry.check_fn is _delegate_local_check_fn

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

    def test_null_timeout_rejected(self):
        # an explicit timeout: None must be rejected — execute()'s args.get
        # does not fall back to the default when the key is present with None,
        # so int(None) would raise an uncaught TypeError there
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

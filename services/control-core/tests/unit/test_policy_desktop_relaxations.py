"""Unit tests pinning the desktop policy relaxations (D2 — intentional).

`configs/policy.yaml` deliberately ships two desktop product capabilities:

1. `shell.require_workspace_workdir: false` — a desktop agent may work
   anywhere the user asks, so policy must NOT enforce workspace
   containment for shell workdirs or file paths.
2. `shell.run` is NOT in `forbidden_tools` — it stays reachable through
   the policy approval path instead of being auto-rejected as forbidden.

The config-value tests (TestDesktopRelaxationConfig) fail if a relaxation
is reverted. The behavior tests pin currently-observable policy behaviour;
each comment states the exact mechanism it exercises.
"""

import pytest
import yaml

from packages.policy.capability_token import TokenIssuer
from packages.policy.policy_engine import PolicyEngine
from packages.policy.tool_registry import ToolRegistry


def _load_policy_config() -> dict:
    with open("configs/policy.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.mark.unit
class TestDesktopRelaxationConfig:
    """The relaxation values in configs/policy.yaml are intentional."""

    def test_shell_require_workspace_workdir_is_false(self):
        config = _load_policy_config()
        shell = config["policy"].get("shell", {})
        assert shell.get("require_workspace_workdir") is False

    def test_workspace_only_is_false(self):
        config = _load_policy_config()
        assert config["policy"].get("workspace_only") is False

    def test_shell_run_not_in_forbidden_tools(self):
        config = _load_policy_config()
        assert "shell.run" not in config["policy"].get("forbidden_tools", [])


@pytest.mark.unit
class TestDesktopRelaxationBehavior:
    """Policy must not reject out-of-workspace locations on the desktop."""

    def _engine(self) -> PolicyEngine:
        registry = ToolRegistry(config_path="configs/tools.yaml")
        issuer = TokenIssuer("test-secret")
        return PolicyEngine(registry, issuer, config_path="configs/policy.yaml")

    def test_shell_workdir_outside_workspace_routes_to_approval(self):
        # Mechanism: shell.execute is category "system", so _check_args_safety
        # never applies a workdir path check. Pinned here: an out-of-workspace
        # workdir is not rejected and lands on the approval path.
        engine = self._engine()
        result = engine.check(
            "task-1", "step-1", "shell.execute",
            {"command": "echo hi", "workdir": "D:/tmp/outside-workspace"},
        )
        assert result.requires_approval is True
        assert "approval" in result.reason.lower()
        assert "workspace" not in result.reason.lower()
        assert "forbidden" not in result.reason.lower()

    def test_file_write_outside_workspace_allowed(self):
        # Mechanism: forbidden_path_prefixes does not cover user directories,
        # so allowance holds regardless of workspace_only. Pinned here:
        # writing into a user directory is allowed and yields a token.
        engine = self._engine()
        result = engine.check(
            "task-1", "step-1", "file.write_docx",
            {
                "output_path": "C:/Users/someone/Documents/report.docx",
                "title": "Report",
                "paragraphs": ["Hello"],
            },
        )
        assert result.allowed is True
        assert result.token is not None
        assert "workspace" not in result.reason.lower()

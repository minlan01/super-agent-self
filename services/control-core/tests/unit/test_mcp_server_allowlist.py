"""Tests for the MCP server allowlist (scripts/mcp_server.py).

X5: tools/call must enforce the same _ALLOWED_PREFIXES whitelist that
tools/list uses — an external MCP client must not reach shell.execute
(or any non-exposed tool) even though the tool is registered locally.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[2]  # services/control-core
_SCRIPT = _ROOT / "scripts" / "mcp_server.py"


def _load_mcp_server():
    """scripts/ is not an importable package — load by file path."""
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    spec = importlib.util.spec_from_file_location("mcp_server", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mcp_server():
    return _load_mcp_server()


@pytest.fixture
def stub_auto_import(monkeypatch):
    """No-op packages.executor.tools._auto_import for these tests.

    _call_tool/_list_tools import it at function level to register all
    tools, but in a full-suite run the singleton tool_registry can already
    hold entries whose tool modules were purged from sys.modules by earlier
    tests — a fresh import then aborts with "Tool already registered".
    These tests exercise the allowlist, not tool registration, so skip it.
    """
    monkeypatch.setitem(
        sys.modules,
        "packages.executor.tools._auto_import",
        types.ModuleType("packages.executor.tools._auto_import"),
    )


class TestCallToolAllowlist:
    @pytest.mark.asyncio
    async def test_deny_shell_execute_before_fetching_tool(self, mcp_server, stub_auto_import, monkeypatch):
        from packages.policy.unified_registry import tool_registry

        get_instance = MagicMock(name="get_tool_instance")
        monkeypatch.setattr(tool_registry, "get_tool_instance", get_instance)

        result = await mcp_server._call_tool("shell.execute", {"command": "echo pwned"})

        assert result["isError"] is True
        assert "not exposed" in result["content"][0]["text"]
        # The check runs before the registry is consulted: the tool was
        # never fetched, so it was never executed.
        get_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_allow_file_read_reaches_registry(self, mcp_server, stub_auto_import, monkeypatch):
        from packages.policy.unified_registry import tool_registry

        fake_tool = MagicMock(name="file.read tool")
        fake_tool.execute = AsyncMock(
            return_value=MagicMock(success=True, output="ok", error=None)
        )
        get_instance = MagicMock(name="get_tool_instance", return_value=fake_tool)
        monkeypatch.setattr(tool_registry, "get_tool_instance", get_instance)

        result = await mcp_server._call_tool("file.read", {"path": "x.txt"})

        get_instance.assert_called_once_with("file.read")
        assert result["isError"] is False
        assert result["content"][0]["text"] == "ok"


class TestListTools:
    def test_list_tools_never_lists_shell_execute(self, mcp_server, stub_auto_import):
        # Pull in the two real tools this assertion needs. ValueError means
        # the registry already holds the entry while the module was purged
        # from sys.modules by an earlier test — the existing entry is what
        # _list_tools reads, so it is safe to continue.
        for module in ("bash_tool", "file_tools"):
            try:
                __import__(f"packages.executor.tools.{module}")
            except ValueError:
                pass

        names = [t["name"] for t in mcp_server._list_tools()]
        assert "shell.execute" not in names
        # Sanity: the filter isn't vacuously dropping everything.
        assert "file.read" in names

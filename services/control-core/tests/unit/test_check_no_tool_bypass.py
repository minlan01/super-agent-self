"""Tests for scripts/check_no_tool_bypass.py（routes/shell 直连工具类旁路守卫）.

脚本不在任何包里，按路径加载（有 __main__ 保护，import 无副作用）。模块级的
REPO / SCAN_TARGETS / KNOWN_DEBT 用 monkeypatch 指到 tmp_path 里搭的假目录树，
直接调 main()，用 capsys 看输出。

假目录树里两份 routes 文件各有一行禁止 import（都写死在第 4 行），豁免表如实
登记这两行；apps/personal_shell/repl.py 默认干净，需要未登记旁路的用例自己改。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]  # services/control-core
_SCRIPT = _ROOT / "scripts" / "check_no_tool_bypass.py"

_TOOLS = "packages.executor.tools"
_DESKTOP = "apps/api_server/routes/desktop.py"
_SYSCONF = "apps/api_server/routes/system_config.py"
_SHELL_REPL = "apps/personal_shell/repl.py"

# 如实登记的豁免表：键是正斜杠路径 + 行号，值是该行实际 import 的模块。
_HONEST_DEBT = {
    f"{_DESKTOP}:4": f"{_TOOLS}.desktop_tools",
    f"{_SYSCONF}:4": f"{_TOOLS}.capability_tools",
}

_ROUTES_DESKTOP = [
    '"""fake desktop route."""',
    "",
    "def list_windows():",
    f"    from {_TOOLS}.desktop_tools import WindowManagerTool",
    "    return WindowManagerTool()",
]

# 旁路修掉后的样子：第 4 行不再 import 工具类。
_ROUTES_DESKTOP_FIXED = [
    '"""fake desktop route."""',
    "",
    "def list_windows():",
    '    return tool_gateway.run("window.list")',
    "",
]

_ROUTES_SYSCONF = [
    '"""fake system_config route."""',
    "",
    "def list_slots_route():",
    f"    from {_TOOLS}.capability_tools import list_slots",
    "    return list_slots()",
]

_SHELL_REPL_CLEAN = [
    '"""fake repl."""',
    "",
    "def run():",
    "    return None",
]


def _write(root: Path, rel: str, lines: list[str]) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def guard(tmp_path, monkeypatch):
    """加载脚本，并把 REPO / 扫描范围 / 豁免表指到 tmp_path 下的假目录树。"""
    spec = importlib.util.spec_from_file_location("check_no_tool_bypass", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    _write(tmp_path, _DESKTOP, _ROUTES_DESKTOP)
    _write(tmp_path, _SYSCONF, _ROUTES_SYSCONF)
    _write(tmp_path, _SHELL_REPL, _SHELL_REPL_CLEAN)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.setattr(
        mod,
        "SCAN_TARGETS",
        [tmp_path / "apps/api_server/routes", tmp_path / "apps/personal_shell"],
    )
    monkeypatch.setattr(mod, "KNOWN_DEBT", dict(_HONEST_DEBT))
    return mod


def test_unregistered_import_fails_and_lists_the_file(guard, capsys):
    _write(
        guard.REPO,
        _SHELL_REPL,
        ["def run():", f"    import {_TOOLS}.base", "    return None"],
    )

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "apps/personal_shell/repl.py:2" in out
    assert f"imports {_TOOLS}.base" in out
    assert "已登记历史债务" not in out


def test_registered_import_with_matching_module_passes(guard, capsys):
    assert guard.main() == 0

    out = capsys.readouterr().out
    assert "PASS" in out
    assert "已登记历史债务 2 处" in out


def test_registered_line_with_different_module_fails(guard, capsys):
    # 行号还在表里，但登记的模块与这一行实际 import 的不一致：不能豁免。
    guard.KNOWN_DEBT[f"{_DESKTOP}:4"] = f"{_TOOLS}.other_tools"

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert f"{_DESKTOP}:4" in out
    assert f"imports {_TOOLS}.desktop_tools" in out
    assert "登记的模块与实际不符" in out
    assert f"{_TOOLS}.other_tools" in out
    # 模块不符已经当作违规报过，不再作为失效登记重复报。
    assert "已失效" not in out


def test_stale_entry_when_registered_line_no_longer_imports(guard, capsys):
    # 旁路修掉了（那一行改走网关），登记忘删：没有未登记违规，也必须报出来。
    _write(guard.REPO, _DESKTOP, _ROUTES_DESKTOP_FIXED)

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "已失效" in out
    assert f"{_DESKTOP}:4" in out
    assert f"{_TOOLS}.desktop_tools" in out
    assert "未登记的旁路" not in out


def test_stale_entry_when_line_number_drifts(guard, capsys):
    # 上面多了一行，import 从第 4 行漂到第 5 行：新行是未登记违规，旧登记同时失效。
    _write(guard.REPO, _DESKTOP, ["# extra line", *_ROUTES_DESKTOP])

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert f"{_DESKTOP}:5" in out
    assert f"{_DESKTOP}:4" in out
    assert "已失效" in out


def test_stale_entry_when_file_is_missing(guard, capsys):
    (guard.REPO / _DESKTOP).unlink()

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "已失效" in out
    assert f"{_DESKTOP}:4" in out


def test_windows_backslash_path_is_exempted_by_forward_slash_key(guard):
    """rglob 在 Windows 上给出反斜杠路径；豁免键是正斜杠，必须照样对得上。"""
    native = guard.REPO.joinpath(*_DESKTOP.split("/"))
    if sys.platform == "win32":
        assert "\\" in str(native.relative_to(guard.REPO))  # 前提：确实是反斜杠路径

    assert guard.check_file(native, guard.REPO, set()) == []

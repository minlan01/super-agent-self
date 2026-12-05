"""Tests for scripts/check_no_tool_bypass.py（routes/shell 直连工具类旁路守卫）.

脚本不在任何包里，按路径加载（有 __main__ 保护，import 无副作用）。模块级的
REPO / SCAN_TARGETS / KNOWN_DEBT 用 monkeypatch 指到 tmp_path 里搭的假目录树，
直接调 main()，用 capsys 看输出。

假目录树里两份 routes 文件各有一行禁止 import（都写死在第 4 行），豁免表如实
登记这两行；apps/personal_shell/repl.py 默认干净，需要未登记旁路的用例自己改。
"""

from __future__ import annotations

import importlib.util
import os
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

# system_config 旁路修掉后的样子：第 4 行不再 import 工具模块。
_ROUTES_SYSCONF_FIXED = [
    '"""fake system_config route."""',
    "",
    "def list_slots_route():",
    "    return slot_helper.list_slots()",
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


def test_file_that_cannot_be_decoded_is_listed_not_treated_as_clean(guard, capsys):
    # 未登记的文件读不了：以前被当成「没有违规」，守卫照样 PASS。
    (guard.REPO / _SHELL_REPL).write_bytes(b"\xff\xfe\x00")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "无法读取或解析" in out
    assert _SHELL_REPL in out
    assert "PASS" not in out


def test_file_with_syntax_error_is_listed_not_raised(guard, capsys):
    # 语法错误以前带着 SyntaxError 的堆栈逃出 main()；现在点名报 FAIL。
    (guard.REPO / _SHELL_REPL).write_text("def (\n", encoding="utf-8")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "无法读取或解析" in out
    assert _SHELL_REPL in out
    assert "PASS" not in out


def test_module_mismatch_alone_does_not_suggest_registering(guard, capsys):
    # 只有「模块不符」一种问题：键已经在表里，再提示去 KNOWN_DEBT 登记就自相矛盾。
    guard.KNOWN_DEBT[f"{_DESKTOP}:4"] = f"{_TOOLS}.other_tools"

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "登记的模块与实际不符" in out
    assert "或在 KNOWN_DEBT 登记" not in out
    assert "未登记的旁路" not in out


def test_registered_file_unreadable_is_not_also_reported_stale(guard, capsys):
    # 登记过的文件读不了：它已由「读不了」一节带着正确的建议报过，再进「失效登记」
    # 建议「删掉这条登记」就是错的。
    (guard.REPO / _DESKTOP).write_bytes(b"\xff\xfe\x00")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "无法读取或解析" in out
    assert _DESKTOP in out
    assert "已失效" not in out
    assert "删掉这条登记" not in out


def test_fail_sections_come_in_order_violations_stale_unreadable(guard, capsys):
    # 三节同时出现：违规 → 失效登记 → 读不了。失效的那条来自 sysconf（旁路修掉了）；
    # 读不了的是登记过的 desktop，按规则不算失效（见上一个用例），两节互不重叠。
    _write(
        guard.REPO,
        _SHELL_REPL,
        ["def run():", f"    import {_TOOLS}.base", "    return None"],
    )
    _write(guard.REPO, _SYSCONF, _ROUTES_SYSCONF_FIXED)
    (guard.REPO / _DESKTOP).write_bytes(b"\xff\xfe\x00")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert out.index("未登记的旁路") < out.index("已失效") < out.index("无法读取或解析")
    assert f"{_SYSCONF}:4" in out   # 失效的那条登记
    assert f"{_DESKTOP}:4" not in out   # 读不了的登记过文件不算失效


def test_file_with_utf8_bom_is_checked_not_reported_unreadable(guard, capsys):
    # 带 BOM 的合法 .py 以前让 ast.parse 抛异常，被当成「读不了」还叫用户去修——误报。
    (guard.REPO / _SHELL_REPL).write_text(f"\ufeffimport {_TOOLS}.base\n", encoding="utf-8")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "未登记的旁路" in out
    assert f"{_SHELL_REPL}:1" in out
    assert "无法读取或解析" not in out


def test_missing_scan_target_is_reported_not_skipped(guard, capsys):
    # 扫描目标不存在以前什么都不做，守卫照样 PASS。
    guard.SCAN_TARGETS.append(guard.REPO / "apps/personal_shell/gone")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "无法读取或解析" in out
    assert "apps/personal_shell/gone" in out
    assert "扫描目标不存在" in out
    assert "PASS" not in out


def test_unreadable_subdirectory_is_reported_not_skipped(guard, capsys, monkeypatch):
    # os.walk 进不去的子目录默认被吞掉；守卫没检查里面的文件却退出 0。
    locked = guard.REPO / "apps/personal_shell/locked"
    locked.mkdir()
    real_walk = os.walk

    def walk_with_locked_dir(top, *args, onerror=None, **kwargs):
        if Path(top) == guard.REPO / "apps/personal_shell":
            onerror(PermissionError(13, "拒绝访问", str(locked)))
        return real_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(os, "walk", walk_with_locked_dir)

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "无法读取或解析" in out
    assert "apps/personal_shell/locked" in out
    assert "拒绝访问" in out
    assert "PASS" not in out


def test_unreadable_listing_carries_the_reason(guard, capsys):
    # 清单只给路径不好定位：语法错误带上行号。
    (guard.REPO / _SHELL_REPL).write_text("x = 1\n" * 6 + "def (\n", encoding="utf-8")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert f"{_SHELL_REPL}  （SyntaxError 第 7 行）" in out


def test_windows_backslash_path_is_exempted_by_forward_slash_key(guard):
    """os.walk 在 Windows 上给出反斜杠路径；豁免键是正斜杠，必须照样对得上。"""
    native = guard.REPO.joinpath(*_DESKTOP.split("/"))
    if sys.platform == "win32":
        assert "\\" in str(native.relative_to(guard.REPO))  # 前提：确实是反斜杠路径

    assert guard.check_file(native, guard.REPO, set()) == []


def test_locked_scan_target_shelters_its_registered_entries(guard, capsys, monkeypatch):
    # 扫描目标目录本身进不去（例如被锁）：下面的文件一个都没检查，登记无从判断失效。
    # 否则同一次输出里既说「这个目录读不了」，又建议「删掉它下面的登记」，自相矛盾。
    routes = guard.REPO / "apps/api_server/routes"
    real_walk = os.walk

    def walk_with_locked_root(top, *args, onerror=None, **kwargs):
        if Path(top) == routes:
            onerror(PermissionError(13, "拒绝访问", str(routes)))
            return iter(())   # 真进不去的根目录：os.walk 报错后一个条目都不产出
        return real_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(os, "walk", walk_with_locked_root)

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "apps/api_server/routes  （拒绝访问）" in out   # 「读不了」一节里
    assert "已失效" not in out
    assert f"{_DESKTOP}:4" not in out
    assert f"{_SYSCONF}:4" not in out


def test_walk_error_without_filename_falls_back_to_walk_root(guard, capsys, monkeypatch):
    # Windows 上中途列举失败时 OSError.filename 可能是 None：以前 Path(None) 抛 TypeError
    # 逃出 main()。现在退回到正在遍历的根目录，回调自己绝不抛异常。
    routes = guard.REPO / "apps/api_server/routes"
    real_walk = os.walk

    def walk_with_nameless_error(top, *args, onerror=None, **kwargs):
        if Path(top) == routes:
            onerror(PermissionError(13, "拒绝访问", None))
        return real_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(os, "walk", walk_with_nameless_error)

    assert guard.main() == 1   # 以前在这里以 TypeError 逃出

    out = capsys.readouterr().out
    assert "apps/api_server/routes  （拒绝访问）" in out


def test_syntax_error_without_line_number_never_prints_none(guard, capsys):
    # 含 NUL 字节的 .py 让 ast.parse 抛 lineno=None 的 SyntaxError：以前打印「第 None 行」。
    (guard.REPO / _SHELL_REPL).write_bytes(b"a\x00b")

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert f"{_SHELL_REPL}  （SyntaxError 行号未知）" in out
    assert "None" not in out


def test_missing_scan_target_does_not_shelter_its_registered_entries(guard, capsys):
    # 扫描目标不存在 ≠ 进不去：目录已经没了，旁路不可能存在，它下面的登记确实过期了，
    # 不能像进不去的目录那样免于「失效」。
    guard.SCAN_TARGETS[0] = guard.REPO / "apps/api_server/routes_gone"
    gone_key = "apps/api_server/routes_gone/desktop.py:4"
    guard.KNOWN_DEBT[gone_key] = f"{_TOOLS}.desktop_tools"

    assert guard.main() == 1

    out = capsys.readouterr().out
    assert "扫描目标不存在" in out
    assert "已失效" in out
    assert f"  {gone_key}  " in out   # 「已失效」一节的行格式：键  登记为 模块

#!/usr/bin/env python3
"""检测 routes/personal_shell 中「直接 import 工具类」的旁路。

import-linter 的 forbidden 契约会把 dependencies→orchestrator→tools/base
这种合法的间接链也判违规（因为 _auto_import 把所有工具都 import 一遍
触发 @register）。本脚本用 AST 精确检测「函数内 import 具体工具类文件」
的直连旁路，规避传递依赖误报。

用法：
    python scripts/check_no_tool_bypass.py
退出码：0 = 通过（无新增旁路），1 = 发现违规

P0.4：已登记的历史旁路在 KNOWN_DEBT 里，作为豁免（各条性质见表内注释）。
P0.5 修复后逐条从 KNOWN_DEBT 删除，最终本脚本零豁免。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# 检查范围：routes 全部 + apps/personal_shell 整个目录
SCAN_TARGETS = [
    REPO / "apps/api_server/routes",
    REPO / "apps/personal_shell",
]

# 禁止直接 import 的模块前缀
FORBIDDEN_PREFIXES = (
    "packages.executor.tools.",
    "packages.executor.tools",
)

# P0.5 TODO: 已登记的历史旁路（文件:行号 → 原因）。修复后逐条删除。
# 格式："相对路径:lineno"
KNOWN_DEBT = {
    # 真实旁路：路由里直接实例化工具类并调 .execute()，只靠 HTTP desktop/read 权限把门。
    # 改走 PolicyEngine / ToolGateway 需要 grant 与 lease，属独立工单，待出方案。
    "apps/api_server/routes/desktop.py:122",      # list_windows: WindowManagerTool() 直 new
    "apps/api_server/routes/desktop.py:145",      # take_screenshot: DesktopScreenshot() 直 new
    # 仅辅助：调用的是槽位读写的普通函数（capability_tools 的 list_slots / save_slot /
    # delete_slot），不执行工具；违反分层约定，待把辅助函数迁出 tools 模块。
    "apps/api_server/routes/system_config.py:268",  # list_slots
    "apps/api_server/routes/system_config.py:278",  # save_slot
    "apps/api_server/routes/system_config.py:291",  # delete_slot
    "apps/api_server/routes/system_config.py:310",  # 生成路径：list_slots / save_slot
}


def _forbidden_modules_in_node(node: ast.AST) -> list[tuple[int, str]]:
    """从 AST 节点提取所有 import 语句里指向禁止模块的 (lineno, module)。"""
    hits: list[tuple[int, str]] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Import):
            for alias in sub.names:
                if alias.name.startswith(FORBIDDEN_PREFIXES):
                    hits.append((sub.lineno, alias.name))
        elif isinstance(sub, ast.ImportFrom):
            mod = sub.module or ""
            if mod.startswith(FORBIDDEN_PREFIXES):
                hits.append((sub.lineno, mod))
    return hits


def check_file(path: Path, repo_root: Path) -> list[tuple[int, str, str]]:
    """返回 [(lineno, module, rel_path), ...] 的违规清单。"""
    try:
        src = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    tree = ast.parse(src, filename=str(path))
    rel = path.relative_to(repo_root).as_posix()
    violations: list[tuple[int, str, str]] = []
    for lineno, mod in _forbidden_modules_in_node(tree):
        debt_key = f"{rel}:{lineno}"
        if debt_key in KNOWN_DEBT:
            continue   # 已登记债务，P0.5 修复
        violations.append((lineno, mod, rel))
    return violations


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        # Windows 的 GBK 控制台编不了 emoji，不兜底的话打印即崩。
        sys.stdout.reconfigure(errors="replace")

    all_violations: list[tuple[int, str, str]] = []
    for target in SCAN_TARGETS:
        if target.is_file():
            all_violations.extend(check_file(target, REPO))
        elif target.is_dir():
            for py in target.rglob("*.py"):
                all_violations.extend(check_file(py, REPO))

    if not all_violations:
        print("✅ check_no_tool_bypass: PASS — 无新增 routes/shell 直连工具类旁路")
        print(f"   （已登记历史债务 {len(KNOWN_DEBT)} 处，待 P0.5 修复）")
        return 0

    print("❌ check_no_tool_bypass: FAIL — 发现未登记的旁路：\n")
    for lineno, mod, rel in all_violations:
        print(f"  {rel}:{lineno}  imports {mod}")
    print(
        "\n这是新增的旁路。修复方式：改走 ToolRunner / ToolGateway（P0.5），"
        "或在 KNOWN_DEBT 登记为已知债务。"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""检测 routes/personal_shell 中「直接 import 工具类」的旁路。

import-linter 的 forbidden 契约会把 dependencies→orchestrator→tools/base
这种合法的间接链也判违规（因为 _auto_import 把所有工具都 import 一遍
触发 @register）。本脚本用 AST 精确检测「函数内 import 具体工具类文件」
的直连旁路，规避传递依赖误报。

用法：
    python scripts/check_no_tool_bypass.py
退出码：0 = 通过（无新增旁路、登记全部对得上），1 = 发现违规或失效的登记

P0.4：已登记的历史旁路在 KNOWN_DEBT 里，作为豁免（各条性质见表内注释）。
P0.5 修复后逐条从 KNOWN_DEBT 删除，最终本脚本零豁免。
豁免要求「文件:行号」与登记的模块同时对得上：行号在表里但模块不同，照样算违规。
每次扫描后自查 KNOWN_DEBT：一次都没被真实 import 命中的登记（文件没了、行号漂了、
那一行已无禁止 import）算失效，同样退出 1，免得旁路修掉了登记还留着、表悄悄烂掉。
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

# P0.5 TODO: 已登记的历史旁路（文件:行号 → 该行 import 的禁止模块）。修复后逐条删除。
# 格式：键 "相对路径:lineno"，值是该行实际 import 的模块——两者同时对得上才豁免。
KNOWN_DEBT = {
    # 真实旁路：路由里直接实例化工具类并调 .execute()，只靠 HTTP desktop/read 权限把门。
    # 改走 PolicyEngine / ToolGateway 需要 grant 与 lease，属独立工单，待出方案。
    "apps/api_server/routes/desktop.py:122":  # list_windows: WindowManagerTool() 直 new
        "packages.executor.tools.desktop_tools",
    "apps/api_server/routes/desktop.py:145":  # take_screenshot: DesktopScreenshot() 直 new
        "packages.executor.tools.desktop_tools",
    # 仅辅助：调用的是槽位读写的普通函数（capability_tools 的 list_slots / save_slot /
    # delete_slot），不执行工具；违反分层约定，待把辅助函数迁出 tools 模块。
    "apps/api_server/routes/system_config.py:268":  # list_slots
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:278":  # save_slot
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:291":  # delete_slot
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:310":  # 生成路径：list_slots / save_slot
        "packages.executor.tools.capability_tools",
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


def check_file(
    path: Path, repo_root: Path, matched: set[str]
) -> list[tuple[int, str, str, str | None]]:
    """返回 [(lineno, module, rel_path, 登记的模块或 None), ...] 的违规清单。

    豁免要「文件:行号」与登记的模块同时对得上；被真实 import 命中的登记键记进
    matched，供 main() 自查哪些登记已经失效。
    """
    try:
        src = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    tree = ast.parse(src, filename=str(path))
    rel = path.relative_to(repo_root).as_posix()
    violations: list[tuple[int, str, str, str | None]] = []
    for lineno, mod in _forbidden_modules_in_node(tree):
        debt_key = f"{rel}:{lineno}"
        registered = KNOWN_DEBT.get(debt_key)
        if registered is not None:
            # 这一行登记过：模块一致才豁免，不一致算违规（带出登记的模块）。
            # 两种情况都算命中，免得同一条登记在失效清单里再报一遍。
            matched.add(debt_key)
            if registered == mod:
                continue   # 已登记债务，P0.5 修复
        violations.append((lineno, mod, rel, registered))
    return violations


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        # Windows 的 GBK 控制台编不了 emoji，不兜底的话打印即崩。
        sys.stdout.reconfigure(errors="replace")

    all_violations: list[tuple[int, str, str, str | None]] = []
    matched: set[str] = set()  # 被真实 import 命中的登记键
    for target in SCAN_TARGETS:
        if target.is_file():
            all_violations.extend(check_file(target, REPO, matched))
        elif target.is_dir():
            for py in target.rglob("*.py"):
                all_violations.extend(check_file(py, REPO, matched))

    # 自查：一次都没被命中的登记就是失效了（文件没了、行号漂了、那一行已无禁止 import）。
    stale = [key for key in KNOWN_DEBT if key not in matched]

    if not all_violations and not stale:
        print("✅ check_no_tool_bypass: PASS — 无新增 routes/shell 直连工具类旁路")
        print(f"   （已登记历史债务 {len(KNOWN_DEBT)} 处，待 P0.5 修复）")
        return 0

    if all_violations:
        print("❌ check_no_tool_bypass: FAIL — 发现未登记的旁路：\n")
        for lineno, mod, rel, registered in all_violations:
            print(f"  {rel}:{lineno}  imports {mod}")
            if registered is not None:
                print(f"      登记的模块与实际不符：KNOWN_DEBT 登记为 {registered}")
        print(
            "\n这是新增的旁路。修复方式：改走 ToolRunner / ToolGateway（P0.5），"
            "或在 KNOWN_DEBT 登记为已知债务。"
        )

    if stale:
        if all_violations:
            print()   # 跟上面的违规清单隔一个空行
        print(f"❌ check_no_tool_bypass: FAIL — KNOWN_DEBT 有 {len(stale)} 条登记已失效：\n")
        for key in stale:
            print(f"  {key}  登记为 {KNOWN_DEBT[key]}")
        print(
            "\n失效 = 文件不存在、行号漂了、或那一行已经没有禁止 import。"
            "确认旁路已修掉就从 KNOWN_DEBT 删掉这条登记，行号漂了的改成新行号。"
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())

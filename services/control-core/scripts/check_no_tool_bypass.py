#!/usr/bin/env python3
"""检测 routes/personal_shell 中「直接 import 工具类」的旁路。

import-linter 的 forbidden 契约会把 dependencies→orchestrator→tools/base
这种合法的间接链也判违规（因为 _auto_import 把所有工具都 import 一遍
触发 @register）。本脚本用 AST 精确检测「函数内 import 具体工具类文件」
的直连旁路，规避传递依赖误报。

用法：
    python scripts/check_no_tool_bypass.py
退出码：0 = 通过（无新增旁路、登记全部对得上），1 = 发现违规或失效的登记；
    有文件读不了或解析不了同样退出 1（守卫没检查到的文件不能当成干净）

P0.4：已登记的历史旁路在 KNOWN_DEBT 里，作为豁免（各条性质见表内注释）。
P0.5 修复后逐条从 KNOWN_DEBT 删除，最终本脚本零豁免。
豁免要求「文件:行号」与登记的模块同时对得上：行号在表里但模块不同，照样算违规。
每次扫描后自查 KNOWN_DEBT：一次都没被真实 import 命中的登记（文件没了、行号漂了、
那一行已无禁止 import）算失效，同样退出 1，免得旁路修掉了登记还留着、表悄悄烂掉。
"""

from __future__ import annotations

import ast
import os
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
    "apps/api_server/routes/system_config.py:273":  # list_slots
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:283":  # save_slot
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:296":  # delete_slot
        "packages.executor.tools.capability_tools",
    "apps/api_server/routes/system_config.py:315":  # 生成路径：list_slots / save_slot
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


class UnreadableSourceError(Exception):
    """文件读不了（IO 错误、不是 UTF-8）或解析不了（语法错误）：守卫没能检查它。"""

    def __init__(self, rel_path: str, reason: str) -> None:
        super().__init__(rel_path)
        self.rel_path = rel_path   # 相对仓库根的正斜杠路径
        self.reason = reason       # 读不了的原因，随清单打印


def _oserror_reason(exc: OSError) -> str:
    """OSError 的原因文案：strerror 可能是 None，为空就用异常的类名。"""
    return exc.strerror or type(exc).__name__


def _walk_error_path(exc: OSError, root: Path) -> str:
    """os.walk 报错指向的目录（相对仓库根的正斜杠路径）。绝不抛异常。

    filename 可能是 None（Windows 上中途列举失败时见过）：退回到正在遍历的根目录 root；
    filename 不在仓库下时退回到它的原始字符串。
    """
    if exc.filename:
        try:
            return Path(exc.filename).relative_to(REPO).as_posix()
        except (TypeError, ValueError):
            return str(exc.filename)
    try:
        return root.relative_to(REPO).as_posix()
    except ValueError:
        return str(root)


def check_file(
    path: Path, repo_root: Path, matched: set[str]
) -> list[tuple[int, str, str, str | None]]:
    """返回 [(lineno, module, rel_path, 登记的模块或 None), ...] 的违规清单。

    豁免要「文件:行号」与登记的模块同时对得上；被真实 import 命中的登记键记进
    matched，供 main() 自查哪些登记已经失效。
    文件读不了或解析不了时抛 UnreadableSourceError（带原因）：没检查过的不能算干净。
    """
    rel = path.relative_to(repo_root).as_posix()
    try:
        # utf-8-sig：仓库里有带 BOM 的合法源文件，按 utf-8 读会让 ast.parse 抛异常，
        # 把好文件误报成「读不了」。
        src = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as exc:
        # 含 NUL 字节的源文件实测 lineno 是 None：别打印「第 None 行」。
        where = f"第 {exc.lineno} 行" if exc.lineno is not None else "行号未知"
        raise UnreadableSourceError(rel, f"SyntaxError {where}") from exc
    except OSError as exc:
        raise UnreadableSourceError(rel, _oserror_reason(exc)) from exc
    except UnicodeDecodeError as exc:
        raise UnreadableSourceError(rel, "不是 UTF-8") from exc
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
    # (相对路径, 原因)：读不了/解析不了的文件、进不去的目录、不存在的扫描目标
    unreadable: list[tuple[str, str]] = []
    # 进不去的目录（相对路径）：只由 os.walk 的 onerror 登记，不存在的扫描目标不算
    unreadable_dirs: set[str] = set()

    for target in SCAN_TARGETS:
        if target.is_file():
            try:
                all_violations.extend(check_file(target, REPO, matched))
            except UnreadableSourceError as exc:
                unreadable.append((exc.rel_path, exc.reason))
        elif target.is_dir():

            def _on_walk_error(exc: OSError, _root: Path = target) -> None:
                # os.walk 默认吞掉进不去的目录；里面的文件没被检查，不能当成干净。
                # 默认参数绑住正在遍历的根目录：filename 为空时退回到它。
                rel = _walk_error_path(exc, _root)
                unreadable_dirs.add(rel)
                unreadable.append((rel, _oserror_reason(exc)))

            # 就地排序：目录遍历顺序随文件系统走，排一下输出才稳定。
            for dirpath, dirnames, filenames in os.walk(target, onerror=_on_walk_error):
                dirnames.sort()
                filenames.sort()
                for name in filenames:
                    if not name.endswith(".py"):
                        continue
                    try:
                        all_violations.extend(check_file(Path(dirpath) / name, REPO, matched))
                    except UnreadableSourceError as exc:
                        unreadable.append((exc.rel_path, exc.reason))
        else:
            # 目标不存在：以前什么都不做，守卫照样 PASS。
            unreadable.append((target.relative_to(REPO).as_posix(), "扫描目标不存在"))

    # 自查：一次都没被命中的登记就是失效了（文件没了、行号漂了、那一行已无禁止 import）。
    # 登记过的文件读不了的不算失效：它已在「读不了」一节带着正确的建议报过，
    # 这里再建议「删掉这条登记」就是错的。进不去的目录同理：下面的行一个都没检查，
    # 有没有旁路无从得知。不存在的扫描目标不在此列——目录已经没了，旁路不可能存在。
    unreadable_files = {rel for rel, _reason in unreadable}

    def _sheltered(key: str) -> bool:
        # 键指向的文件读不了，或位于进不去的目录之下（含目录本身）：不算失效。
        path = key.rsplit(":", 1)[0]
        if path in unreadable_files:
            return True
        return any(path == d or path.startswith(d + "/") for d in unreadable_dirs)

    stale = [key for key in KNOWN_DEBT if key not in matched and not _sheltered(key)]

    if not all_violations and not stale and not unreadable:
        print("✅ check_no_tool_bypass: PASS — 无新增 routes/shell 直连工具类旁路")
        print(f"   （已登记历史债务 {len(KNOWN_DEBT)} 处，待 P0.5 修复）")
        return 0

    # 登记过但模块不符的行键已在表里，再提示「去 KNOWN_DEBT 登记」就自相矛盾，单独一小节。
    unregistered = [v for v in all_violations if v[3] is None]
    mismatched = [v for v in all_violations if v[3] is not None]

    if unregistered:
        print("❌ check_no_tool_bypass: FAIL — 发现未登记的旁路：\n")
        for lineno, mod, rel, _registered in unregistered:
            print(f"  {rel}:{lineno}  imports {mod}")
        print(
            "\n这是新增的旁路。修复方式：改走 ToolRunner / ToolGateway（P0.5），"
            "或在 KNOWN_DEBT 登记为已知债务。"
        )

    if mismatched:
        if unregistered:
            print()   # 跟上面的小节隔一个空行
        print(
            f"❌ check_no_tool_bypass: FAIL — 有 {len(mismatched)} 行已在 KNOWN_DEBT 登记，"
            "但登记的模块与实际不符：\n"
        )
        for lineno, mod, rel, registered in mismatched:
            print(f"  {rel}:{lineno}  imports {mod}")
            print(f"      KNOWN_DEBT 登记为 {registered}")
        print(
            "\n确认实际 import 没变，就把 KNOWN_DEBT 里登记的模块改成它；"
            "变了就删掉这条登记。"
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

    if unreadable:
        if all_violations or stale:
            print()   # 跟上面的小节隔一个空行
        print(
            f"❌ check_no_tool_bypass: FAIL — 有 {len(unreadable)} 项无法读取或解析"
            "（文件或目录），守卫没有检查它们：\n"
        )
        for rel, reason in unreadable:
            print(f"  {rel}  （{reason}）")
        print(
            "\n没被检查的文件不能当成干净。修好这个文件；"
            "确认它不需要检查，再把它从扫描范围排除。"
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())

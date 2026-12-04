"""Tool Selector — on-demand tool injection for the planner.

Adapted from BaiLongma's src/memory/tool-router.js (MIT license). Injecting
all 48 tool schemas costs 6-9K tokens per planning call and degrades tool
choice accuracy. Selection pipeline:

1. CORE tools are always present (planning essentials).
2. Keyword groups scan the goal (Chinese + English) and pull matching tools.
3. ActionLog keep-alive: tools used in recent steps stay injected so a
   multi-turn workflow does not lose its working set.
4. Fallback pad: if fewer than ``MIN_TOOLS`` are selected, high-frequency
   tools are added — a sparse tool list confuses the model as much as a
   bloated one.

Tool names are matched by substring, so groups survive registry renames.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from typing import Any

# (goal-keyword regex, tool-name substrings to pull)
_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    (r"文件|创建|写入|保存|桌面|导出|file|write|save|desktop|markdown|export",
     ("file", "export", "doc_gen", "checkpoint")),
    (r"搜索|查找|查一下|搜一下|search|find|google|look ?up",
     ("web", "search", "tool.search")),
    (r"网页|网站|链接|网址|抓取|爬|url|http|extract|scrape|browse",
     ("web", "browser", "extract")),
    (r"代码|运行|执行|脚本|命令|安装|编译|python|shell|terminal|exec|run|install|pip",
     ("shell", "code", "terminal", "exec", "run")),
    (r"提醒|定时|闹钟|日程|remind|schedule|alarm|cron",
     ("cron", "notify", "reminder")),
    (r"图片|图像|截图|照片|看图|识别|image|photo|picture|vision|ocr",
     ("image", "vision", "screenshot", "ocr")),
    (r"鼠标|键盘|点击|输入|窗口|桌面|滚|mouse|keyboard|click|type|window|desktop|uia",
     ("desktop",)),
    (r"文档|报告|表格|幻灯|演示|word|excel|ppt|powerpoint|doc|report|slide|spreadsheet",
     ("doc", "file", "export", "image")),
    (r"备份|恢复|回滚|版本|对比|差异|backup|restore|rollback|diff|checkpoint|version",
     ("backup", "checkpoint", "diff", "file")),
    (r"记忆|偏好|我喜欢|记住|上次|之前|历史|recall|memory|prefer|remember|history",
     ("memory", "recall", "context", "session_search", "preference")),
    (r"委派|并行|子任务|同时|delegate|parallel|sub_?agent",
     ("delegate", "parallel", "sub_agent", "agent")),
    (r"浏览器|打开|点击|导航|browser|click|navigate|open",
     ("browser",)),
    (r"消息|发送|通知|邮件|短信|message|send|notify|email|sms|telegram",
     ("message", "notify", "send")),
    (r"技能|学习|skill|learn",
     ("skill",)),
]

# Always injected (planning essentials), matched by substring.
_CORE_PATTERNS: tuple[str, ...] = ("clarify", "todo", "notify", "file.read", "file.write", "tool.search")

# Keep-alive window and fallback pad order.
_ACTIONLOG_WINDOW = 10
MIN_TOOLS = 12
_FALLBACK_PATTERNS: tuple[str, ...] = (
    "web", "file", "search", "clarify", "todo", "notify",
    "shell", "doc", "checkpoint", "memory", "export", "session_search",
    "browser", "cron",
)

# ── ActionLog: recently used tools per session (in-memory) ───────────

_actionlog: dict[str, deque] = {}
_lock = threading.Lock()


def record_tool_use(session_key: str, tool_name: str) -> None:
    """Record a tool usage for keep-alive injection (call after each step)."""
    with _lock:
        dq = _actionlog.setdefault(session_key or "default", deque(maxlen=_ACTIONLOG_WINDOW))
        if tool_name in dq:
            dq.remove(tool_name)
        dq.append(tool_name)


def recent_tools(session_key: str, limit: int = _ACTIONLOG_WINDOW) -> list[str]:
    with _lock:
        dq = _actionlog.get(session_key or "default")
        return list(dq or [])[-limit:]


def reset_actionlog(session_key: str | None = None) -> None:
    with _lock:
        if session_key is None:
            _actionlog.clear()
        else:
            _actionlog.pop(session_key, None)


# ── selection ────────────────────────────────────────────────────────

def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    n = name.lower()
    return any(p in n for p in patterns)


def select_tools(
    tools_summary: list[dict[str, Any]],
    goal: str,
    *,
    session_key: str = "default",
    min_tools: int = MIN_TOOLS,
) -> list[dict[str, Any]]:
    """Filter the full tool summary down to the on-demand set."""
    if not tools_summary:
        return tools_summary

    selected: list[str] = []

    def add_patterns(patterns: tuple[str, ...]) -> None:
        for t in tools_summary:
            name = str(t.get("name", ""))
            if name not in selected and _matches(name, patterns):
                selected.append(name)

    # 1. core
    add_patterns(_CORE_PATTERNS)
    # 2. keyword groups from the goal
    for kw, patterns in _GROUPS:
        if re.search(kw, goal, re.I):
            add_patterns(patterns)
    # 3. actionlog keep-alive
    for name in recent_tools(session_key):
        if any(str(t.get("name", "")) == name for t in tools_summary):
            if name not in selected:
                selected.append(name)
    # 4. fallback pad
    if len(selected) < min_tools:
        add_patterns(_FALLBACK_PATTERNS)

    by_name = {str(t.get("name", "")): t for t in tools_summary}
    result = [by_name[n] for n in selected if n in by_name]
    return result or tools_summary  # never return an empty set

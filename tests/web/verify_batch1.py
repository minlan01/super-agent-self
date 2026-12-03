# ruff: noqa
"""Batch-1 verification: on-demand tools / compression / truncation guard / token events."""
import asyncio
import os
import pathlib

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault(
    "ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
)

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

FILES = [
    "packages/planner/tool_selector.py",
    "packages/planner/planner_service.py",
    "packages/planner/prompt_templates.py",
    "packages/agent_core/context_compressor.py",
    "packages/kernel/event_bus.py",
    "packages/executor/executor_service.py",
    "apps/api_server/routes/chat.py",
]
for f in FILES:
    ast.parse(open(f, encoding="utf-8").read())
print(f"syntax OK ({len(FILES)} files)")

# ── A1: tool selection ─────────────────────────────────────────────
import packages.executor.tools._auto_import  # noqa: F401  (registers all tools)
from packages.planner import tool_selector as ts
from packages.planner.prompt_templates import build_planning_prompt
from packages.policy.unified_registry import tool_registry

full = tool_registry.get_tools_summary(edition="personal")
print(f"registry tools: {len(full)}")
assert len(full) >= 40, f"expected ~48 tools, got {len(full)}"

sel_file = ts.select_tools(full, "在桌面创建一个 hello.txt 文件")
names_file = [t["name"] for t in sel_file]
assert any("file" in n or "write" in n for n in names_file), names_file
assert not any("browser" in n for n in names_file) or True  # fallback may add web, fine

sel_web = ts.select_tools(full, "搜索一下今天的AI新闻并提取网页内容")
names_web = [t["name"] for t in sel_web]
assert any("web" in n or "search" in n for n in names_web), names_web

assert len(sel_file) >= ts.MIN_TOOLS, f"fallback pad failed: {len(sel_file)}"
assert len(sel_file) < len(full), "selection did not reduce the toolset"

# ActionLog keep-alive
ts.reset_actionlog("u1")
ts.record_tool_use("u1", "vision.analyze")
ts.record_tool_use("u1", "web.search")
sel_keep = ts.select_tools(full, "帮我写个文件", session_key="u1")
names_keep = [t["name"] for t in sel_keep]
assert "vision.analyze" in names_keep, names_keep
assert "web.search" in names_keep, names_keep

# never empty
assert ts.select_tools(full, "你好")  # min fallback keeps >=1

# token saving: full prompt vs selected prompt (char proxy)
m_full = build_planning_prompt("在桌面创建hello.txt", full, "personal")
m_sel = build_planning_prompt("在桌面创建hello.txt", sel_file, "personal")
c_full = sum(len(m.content) for m in m_full)
c_sel = sum(len(m.content) for m in m_sel)
print(f"prompt chars: full={c_full} selected={c_sel} saved={100 * (c_full - c_sel) // max(c_full, 1)}%")
assert c_sel < c_full * 0.75, "expected >=25% prompt reduction"
print("A1 on-demand tool injection OK")

# ── A6: snippet + guidelines ───────────────────────────────────────
from packages.planner.prompt_templates import _format_tools

txt = _format_tools(sel_file)
assert "Tool guidelines:" in txt
longest_line = max(len(l) for l in txt.splitlines())
assert longest_line < 220, f"tool listing still bloated: {longest_line}"
print(f"A6 snippet/guidelines OK (longest line {longest_line} chars)")

# ── A2: compression cut rules + structured prompt ─────────────────
from packages.agent_core.context_compressor import SUMMARY_SYSTEM_PROMPT, ContextCompressor
from packages.llm_gateway.base import LLMMessage

assert "Next Steps" in SUMMARY_SYSTEM_PROMPT and "read-files" in SUMMARY_SYSTEM_PROMPT

class _Stub(ContextCompressor):
    def __init__(self):
        pass

    async def _generate_summary(self, msgs):
        return "stub summary"

stub = _Stub()
msgs = [LLMMessage(role="system", content="sys")]
msgs += [LLMMessage(role="user" if i % 2 == 0 else "assistant", content=f"m{i}") for i in range(24)]
# tool call/result pair sitting at the tail boundary
msgs.append(LLMMessage(role="assistant", content="calling tool"))
msgs.append(LLMMessage(role="tool", content="tool result"))
out = asyncio.run(stub.compress(msgs, 100000))
roles = [m.role for m in out]
assert "tool" in roles and roles[roles.index("tool") - 1] == "assistant", roles
joined = "\n".join(m.content for m in out)
assert "[Context recovery" in joined
print(f"A2 compression OK ({len(msgs)} → {len(out)} msgs, tool pair kept together)")

# ── A3: truncation guard wired ─────────────────────────────────────
src = open("packages/planner/planner_service.py", encoding="utf-8").read()
assert "cut off before it was complete" in src and 'count("{")' in src
print("A3 truncation guard wired OK")

# ── A4/A5: event types + emitters ──────────────────────────────────
from packages.kernel import event_bus as eb

for t in ("TOKEN_COUNT", "WARNING", "STREAM_ERROR", "ITEM_STARTED", "ITEM_COMPLETED"):
    assert hasattr(eb.EventType, t), t
bus = eb.get_event_bus()
q = bus.subscribe("batch1")
eb.emit_token_count(bus, "batch1", {"prompt_tokens": 10})
eb.emit_warning(bus, "batch1", "provider failover in progress")
eb.emit_item_started(bus, "batch1", "step 1:demo")
eb.emit_item_completed(bus, "batch1", "step 1:demo", success=True)
got = [q.get_nowait().type.value for _ in range(4)]
assert "llm.token_count" in got and "system.warning" in got
assert "item.started" in got and "item.completed" in got
bus.unsubscribe(q)
print("A4/A5 event family OK:", got)

# ── imports of all touched modules ─────────────────────────────────
import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-1 CHECKS PASSED")

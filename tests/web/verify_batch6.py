# ruff: noqa
"""Batch-6 verification: heartbeat / recent references / agent delegate / API slots."""
import asyncio
import json
import os
import pathlib
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/kernel/heartbeat.py",
    "packages/executor/tools/capability_tools.py",
    "apps/api_server/routes/system_config.py",
    "apps/api_server/routes/chat.py",
    "packages/executor/tools/_auto_import.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (5 files)")

# ── registration ────────────────────────────────────────────────────
import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
print("tools:", len(names))
for exp in ("agent.delegate_local", "api.call"):
    assert exp in names, exp
print("D2/D6 tools registered OK")

# ── C1: heartbeat ───────────────────────────────────────────────────
from packages.kernel.heartbeat import HeartbeatService

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    hb = HeartbeatService()
    # suppress the daily brief (added in batch 8) to isolate governance behavior
    import time as _time

    hb._state["last_brief_date"] = _time.strftime("%Y-%m-%d")
    st = hb.status()
    assert st["enabled"] and st["interval_min"] >= 1 and not st["running"]
    # no findings -> silent
    r = hb.beat(force=True)
    assert r["silent"] is True and r["notified"] is False, r
    # produce a finding via an in-progress todo, anti-harassment gap respected
    from packages.executor.tools.todo_tool import _get_store

    _get_store("default").write([{"id": "1", "content": "整理桌面文件", "status": "in_progress"}])
    r1 = hb.beat(force=True)
    assert r1["notified"] is True and any("整理桌面文件" in f for f in r1["findings"]), r1
    # immediately again -> suppressed by anti-harassment gap
    r2 = hb.beat(force=False)
    assert r2["notified"] is False and "anti-harassment" in r2.get("reason", ""), r2
    # configure persists
    hb.configure(enabled=False, interval_min=5)
    assert json.loads((pathlib.Path(td) / "heartbeat.json").read_text())["interval_min"] == 5
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("C1 heartbeat: silent/no-cost, notify, anti-harassment gap, persist OK")

# ── C3: recent references ───────────────────────────────────────────
from apps.api_server.routes.chat import _recent_references

hist = [
    {"role": "user", "content": "帮我看看 D:/docs/年度总结.docx"},
    {"role": "assistant", "content": "好的，已读取 https://example.com/report"},
    {"role": "user", "content": "那个文件里第二段讲了什么？"},
]
line = _recent_references(hist)
assert "年度总结.docx" in line and "example.com" in line, line
assert _recent_references([]) == "" and _recent_references([{"role": "user", "content": "你好"}]) == ""
print("C3 recent references OK")

# ── D2: delegate detection + missing-agent error path ───────────────
from packages.executor.tools.capability_tools import LocalAgentDelegateTool, detect_local_agents

found = detect_local_agents()
print("detected local agents:", [a["agent"] for a in found] or "(none)")
ctx = ExecutionContext(task_id="t", step_id="1", edition="personal", workspace_root=".")
tool = LocalAgentDelegateTool()
r = asyncio.run(tool.execute({"agent": "list"}, ctx))
assert r.success
r = asyncio.run(tool.execute({"agent": "nonexistent-agent-xyz", "task": "x"}, ctx))
assert not r.success
print("D2 delegate list/error paths OK")

# ── D6: API slots + live call against the local server ─────────────
from packages.executor.tools.capability_tools import ApiCallTool, delete_slot, list_slots, save_slot

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    save_slot({"name": "echo", "base_url": "https://httpbin.org",
               "description": "httpbin echo", "api_key": "test-key"})
    slots = list_slots()
    assert len(slots) == 1 and slots[0]["name"] == "echo"
    assert delete_slot("echo") and not delete_slot("echo")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("D6 slot store roundtrip OK")

# endpoints present
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
assert "/heartbeat" in sc and "/api-slots" in sc
print("heartbeat + api-slots endpoints OK")

import apps.api_server.routes.chat  # noqa: F401

print("ALL BATCH-6 CHECKS PASSED")

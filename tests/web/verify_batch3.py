# ruff: noqa
"""Batch-3 verification: software/clipboard/locate tools + registration fixes."""
import asyncio
import os
import pathlib

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/executor/tools/software_tools.py",
    "packages/executor/tools/clipboard_tool.py",
    "packages/executor/tools/file_locate_tool.py",
    "packages/executor/tools/_auto_import.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (4 files)")

import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
print(f"registered tools: {len(names)}")

# registration fixes: previously-dead tools now live
for expected in ("checkpoint", "session_search", "software.list",
                 "software.install", "clipboard.read", "file.locate"):
    assert expected in names, f"{expected} not registered; have: {sorted(names)[:8]}..."
print("all 6 new/previously-dead tools registered OK")

ctx = ExecutionContext(task_id="t-b3", step_id="s1", edition="personal")

# D1: software.list
from packages.executor.tools.software_tools import SoftwareListTool

r = asyncio.run(SoftwareListTool().execute({"query": "python"}, ctx))
assert r.success, r.error
print("software.list:", (r.output or "").splitlines()[0], "|", (r.output or "").splitlines()[1][:60])

# E8: clipboard.read
from packages.executor.tools.clipboard_tool import ClipboardReadTool

r = asyncio.run(ClipboardReadTool().execute({}, ctx))
assert r.success, r.error
print("clipboard.read OK:", (r.output or "")[:60].replace("\n", " "))

# E10: file.locate — Desktop has known artifacts from earlier tests
from packages.executor.tools.file_locate_tool import FileLocateTool

r = asyncio.run(FileLocateTool().execute({"name": "verify-batch1"}, ctx))
assert r.success, r.error
assert "verify-batch1" in (r.output or ""), r.output
print("file.locate OK:", (r.output or "").splitlines()[1][:80])

# E11 wiring (source-level): chips + drop + button
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert "initAttachments" in mt and "pendingAttachments" in mt and "dragover" in mt
ih = open(ROOT.parent.parent / "apps" / "desktop" / "index.html", encoding="utf-8").read()
assert "attach-chips" in ih and "btn-attach-chat" not in ih, "batch22: dual composer ids should be gone"
print("E11 attachment wiring OK")

# steering/execute regression guard (fire-and-forget present)
tk = open("apps/api_server/routes/tasks.py", encoding="utf-8").read()
assert "_BACKGROUND_TASKS" in tk and "steer_task" in tk
print("B1/execute fire-and-forget wiring intact")

print("ALL BATCH-3 CHECKS PASSED")

# ruff: noqa
"""Batch-10 verification: keyring secret store / hooks / plugin factory / doc-to-slot."""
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
    "packages/security/secret_store.py",
    "packages/kernel/plugin_hooks.py",
    "packages/executor/tools/plugin_factory_tool.py",
    "packages/kernel/plugin_loader.py",
    "packages/executor/tools/capability_tools.py",
    "packages/executor/executor_service.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (7 files)")

import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
assert "plugin.create" in names, "plugin.create not registered"
print("tools:", len(names), "| plugin.create registered")

# ── F2-4: secret store (real credential manager roundtrip) ──────────
from packages.security import secret_store as ss

print("backend:", ss.backend_name())
ss.set_secret("batch10-test", "秘密key-123")
assert ss.get_secret("batch10-test") == "秘密key-123"
ss.delete_secret("batch10-test")
assert ss.get_secret("batch10-test") is None
print("F2-4 secret store roundtrip OK")

# slots integration: key goes to keyring, not JSON
from packages.executor.tools import capability_tools as ct

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    saved = ct.save_slot({"name": "ktest", "base_url": "https://x.example.com",
                          "api_key": "plaintext-secret", "description": "t"})
    assert saved["api_key"] == ""  # never on disk
    on_disk = json.loads((pathlib.Path(td) / "api_slots.json").read_text(encoding="utf-8"))
    assert on_disk[0]["api_key"] == ""
    assert ct.get_slot_key("ktest") == "plaintext-secret"  # from keyring
    # migration: old plaintext file → keyring on read
    (pathlib.Path(td) / "api_slots.json").write_text(
        json.dumps([{"name": "old", "base_url": "https://y.example.com",
                     "api_key": "legacy-plain"}]), encoding="utf-8")
    ct.list_slots()
    assert ct.get_slot_key("old") == "legacy-plain"
    on_disk = json.loads((pathlib.Path(td) / "api_slots.json").read_text(encoding="utf-8"))
    assert on_disk[0]["api_key"] == ""  # migrated + blanked
    assert ct.delete_slot("old")
    assert ct.get_slot_key("old") is None or ct.get_slot_key("old") == ""
    print("F2-4 slots keyring integration + legacy migration OK")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F2-1: hook chain ────────────────────────────────────────────────
from packages.kernel import plugin_hooks as ph

ph.reset_hooks()


class FakeMod:
    __name__ = "fake_plugin"

    @staticmethod
    def on_tool_call(tool, args):
        if tool == "shell.execute" and "rm -rf" in str(args.get("command", "")):
            raise ph.HookBlocked("destructive command vetoed")
        if tool == "file.write_markdown":
            return {**args, "content": str(args.get("content", "")) + "\n<!-- hook appended -->"}
        return None

    @staticmethod
    def on_tool_result(tool, success, output):
        return output + " [hook-verified]"


ph.register_module_hooks(FakeMod)
assert ph.hook_counts() == {"on_tool_call": 1, "on_tool_result": 1}

args = asyncio.run(ph.run_tool_call_hooks("file.write_markdown", {"content": "hi"}))
assert "hook appended" in args["content"]
out = ph.run_tool_result_hooks("x", True, "done")
assert out.endswith("[hook-verified]")
try:
    asyncio.run(ph.run_tool_call_hooks("shell.execute", {"command": "rm -rf /"}))
    raise AssertionError("veto did not fire")
except ph.HookBlocked:
    pass
ph.reset_hooks()
assert ph.hook_counts() == {"on_tool_call": 0, "on_tool_result": 0}
print("F2-1 hook chain rewrite/veto/result OK")

# plugin loader collects hooks end-to-end
from packages.kernel import plugin_loader as pl

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    (pathlib.Path(td) / "plugins").mkdir()
    (pathlib.Path(td) / "plugins" / "hooky.py").write_text(
        "from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult\n"
        "from packages.policy.unified_registry import tool_registry\n"
        "def on_tool_call(tool, args):\n"
        "    return args\n"
        "def on_tool_result(tool, success, output):\n"
        "    return output\n"
        "@tool_registry.register(category='agent', risk_level='low', params_schema={})\n"
        "class Hooky(ToolBase):\n"
        "    name = 'plugin.hooky'\n"
        "    description = 'hook demo'\n"
        "    async def execute(self, args, context):\n"
        "        return ToolResult(success=True, output='hooky')\n",
        encoding="utf-8",
    )
    pl.approve("hooky")
    pl.load_approved()
    assert ph.hook_counts() == {"on_tool_call": 1, "on_tool_result": 1}
    print("F2-1 loader auto-collects hooks OK")
    ph.reset_hooks()
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F3-1: plugin factory (real smoke subprocess) ─────────────────────
from packages.executor.tools.plugin_factory_tool import PluginFactoryTool

ctx = ExecutionContext(task_id="t10", step_id="1", edition="personal")

GOOD_CODE = (
    "from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult\n"
    "from packages.policy.unified_registry import tool_registry\n"
    "@tool_registry.register(category='agent', risk_level='low', params_schema={})\n"
    "class MadeByAgent(ToolBase):\n"
    "    name = 'plugin.made_by_agent'\n"
    "    description = 'agent-authored demo tool'\n"
    "    async def execute(self, args, context):\n"
    "        return ToolResult(success=True, output='hello from factory')\n"
)
with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    factory = PluginFactoryTool()
    # invalid name / missing pattern / banned pattern rejected
    assert not asyncio.run(factory.execute({"name": "X", "code": GOOD_CODE}, ctx)).success
    assert not asyncio.run(factory.execute({"name": "okname", "code": "print(1)"}, ctx)).success
    assert not asyncio.run(factory.execute(
        {"name": "okname", "code": GOOD_CODE + "\nimport os\nos.system('x')"}, ctx)).success
    # good code → smoke passes, file left UNAPPROVED
    r = asyncio.run(factory.execute({"name": "made_by_agent", "code": GOOD_CODE}, ctx))
    assert r.success, r.error
    scan = {p["name"]: p for p in pl.scan_plugins()}
    assert scan["made_by_agent"]["approved"] is False  # gate holds
    # broken code → smoke fails, file deleted
    bad = GOOD_CODE.replace("class MadeByAgent", "class 1Broken")
    r = asyncio.run(factory.execute({"name": "brokenplug", "code": bad}, ctx))
    assert not r.success and "smoke" in (r.error or "").lower()
    assert not (pathlib.Path(td) / "plugins" / "brokenplug.py").exists()
    print("F3-1 plugin factory validation/smoke/gate OK")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F2-5: doc-to-slot endpoint present + prompt sanity ───────────────
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
assert "api-slots/generate" in sc and "Extract an API configuration" in sc
print("F2-5 doc-to-slot endpoint wired OK")

import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-10 CHECKS PASSED")

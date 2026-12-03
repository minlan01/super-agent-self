# ruff: noqa
"""Batch-7 verification: ui.card / rollout / plugin loader / telegram / recovery."""
import asyncio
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
    "packages/kernel/rollout.py",
    "packages/kernel/plugin_loader.py",
    "packages/kernel/heartbeat.py",
    "packages/channels/telegram_channel.py",
    "packages/executor/tools/ui_card_tool.py",
    "packages/executor/executor_service.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (7 files)")

import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
assert "ui.card" in names, "ui.card not registered"
print("tools:", len(names), "| ui.card registered")

# ── D7: ui.card emits event ─────────────────────────────────────────
from packages.executor.tools.ui_card_tool import UiCardTool
from packages.kernel.event_bus import get_event_bus

ctx = ExecutionContext(task_id="t7", step_id="1", edition="personal", principal_id="sess7")
bus = get_event_bus()
q = bus.subscribe("sess7")


async def fire(args):
    return await UiCardTool().execute(args, ctx)


assert asyncio.run(fire({"kind": "progress", "title": "下载进度", "value": 40, "max": 100})).success
assert asyncio.run(fire({"kind": "choice", "title": "选一个", "choices": ["A", "B"]})).success
assert asyncio.run(fire({"kind": "info", "title": "天气", "text": "晴 26°C"})).success
assert not asyncio.run(fire({"kind": "bad", "title": "x"})).success
cards = [q.get_nowait().data for _ in range(3)]
first_card = cards[0]
second_card = cards[1]
third_card = cards[2]
assert first_card.get("kind") == "progress" and first_card.get("value") == 40
assert second_card.get("choices") == ["A", "B"]
assert third_card.get("text") == "晴 26°C"
bus.unsubscribe(q)
print("D7 ui.card emits 3 kinds OK")

# ── D3: rollout append/read/interrupted + E6 ────────────────────────
from packages.kernel import rollout as ro

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    ro.append("task-ok", "task_started", {"steps": 2})
    ro.append("task-ok", "step", {"tool": "file.read", "status": "completed"})
    ro.append("task-ok", "task_finished", {"results": 1})
    ro.append("task-crash", "task_started", {"steps": 3})
    ro.append("task-crash", "step", {"tool": "file.write", "status": "completed"})
    # no terminal event — interrupted

    events = ro.read("task-crash")
    assert len(events) == 2 and events[0]["event"] == "task_started"
    lst = {i["task_id"]: i for i in ro.list_rollouts()}
    assert lst["task-ok"]["finished"] is True and lst["task-crash"]["finished"] is False
    inter = ro.find_interrupted()
    assert len(inter) == 1 and inter[0]["task_id"] == "task-crash", inter
    print("D3 rollout + E6 interrupted scan OK")

    # ── E6 -> heartbeat integration ─────────────────────────────────
    from packages.kernel.heartbeat import HeartbeatService

    hb = HeartbeatService()
    findings = hb._findings()
    assert any("task-crash"[:8] in f for f in findings), findings
    print("E6 heartbeat surfaces interrupted task OK")

    # ── D5: plugin approval gate + load ─────────────────────────────
    from packages.kernel import plugin_loader as pl

    (pathlib.Path(td) / "plugins").mkdir()
    (pathlib.Path(td) / "plugins" / "hello_ext.py").write_text(
        "from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult\n"
        "from packages.policy.unified_registry import tool_registry\n"
        "@tool_registry.register(category='agent', risk_level='low', params_schema={})\n"
        "class HelloExt(ToolBase):\n"
        "    name = 'plugin.hello'\n"
        "    description = 'sample plugin tool'\n"
        "    async def execute(self, args, context):\n"
        "        return ToolResult(success=True, output='hello from plugin')\n",
        encoding="utf-8",
    )
    scan_before = pl.scan_plugins()
    assert scan_before == [{"name": "hello_ext", "approved": False, "loaded": False}]
    pl.approve("hello_ext")
    newly = pl.load_approved()
    assert newly == ["hello_ext"]
    all_names = {t.name for t in tool_registry.list_tools(edition=None)}
    assert "plugin.hello" in all_names
    pl.approve("hello_ext", approved=False)
    assert pl.scan_plugins()[0]["approved"] is False
    print("D5 plugin gate+load OK (plugin.hello loaded)")

os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── B5: telegram pure logic (offline) ───────────────────────────────
from packages.channels import telegram_channel as tg

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    sent = []

    def send(chat, text):
        sent.append((chat, text))

    def run_goal(goal):
        return "ran: " + goal

    def upd(text, chat="555"):
        return {"message": {"chat": {"id": chat}, "text": text}}

    assert tg.handle_update(upd("你好"), send_fn=send, run_goal_fn=run_goal) == "denied"
    code = tg.issue_pairing_code()
    assert tg.handle_update(upd("/start " + code), send_fn=send, run_goal_fn=run_goal) == "paired"
    assert tg.is_allowed("555")
    assert tg.handle_update(upd("/start BADCODE", chat="666"), send_fn=send, run_goal_fn=run_goal) == "pair_failed"
    assert not tg.is_allowed("666")
    assert tg.handle_update(upd("在桌面创建 tg-test.txt"), send_fn=send, run_goal_fn=run_goal) == "handled"
    assert any("ran: 在桌面创建 tg-test.txt" in t for _, t in sent)
    ch = tg.get_telegram_channel()
    status = ch.status()
    assert status["running"] is False and status["configured"] is False
    start_res = ch.start()
    assert start_res.get("started") is False and "bot_token" in start_res.get("reason", "")
    print("B5 telegram pairing/denial/routing offline OK")

os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# endpoints + frontend wiring present
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
for frag in ("/rollouts", "/plugins", "/telegram"):
    assert frag in sc, frag
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert 'case "ui.card"' in mt and "choices" in mt
print("endpoints + frontend card renderer OK")

import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-7 CHECKS PASSED")

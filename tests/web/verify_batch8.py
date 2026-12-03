# ruff: noqa
"""Batch-8 verification: TTS SAPI / form card / file.watch / estop / daily brief."""
import asyncio
import os
import pathlib
import tempfile
import time

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/voice/voice_service.py",
    "packages/executor/tools/ui_card_tool.py",
    "packages/executor/tools/file_watch_tool.py",
    "packages/kernel/watchdog_tools.py",
    "packages/kernel/heartbeat.py",
    "packages/executor/executor_service.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (7 files)")

import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
assert "file.watch" in names, "file.watch not registered"
print("tools:", len(names), "| file.watch registered")

# ── F1-7: TTS SAPI engine (real synthesis) ──────────────────────────
from packages.voice.voice_service import TextToSpeech

tts = TextToSpeech()
assert tts.is_available, "SAPI availability detection failed"
with tempfile.TemporaryDirectory() as td:
    out = str(pathlib.Path(td) / "tts.wav")
    result = tts.synthesize("你好，这是朗读测试。Hello TTS.", output_path=out)
    assert result == out and os.path.getsize(out) > 5000, f"SAPI TTS output too small: {out}"
    print(f"F1-7 SAPI TTS OK ({os.path.getsize(out)//1024}KB wav synthesized)")

# ── F2-6: form card ─────────────────────────────────────────────────
from packages.executor.tools.ui_card_tool import UiCardTool
from packages.kernel.event_bus import get_event_bus

ctx = ExecutionContext(task_id="t8", step_id="1", edition="personal", principal_id="sess8")
bus = get_event_bus()
q = bus.subscribe("sess8")
r = asyncio.run(UiCardTool().execute({
    "kind": "form", "title": "收集信息",
    "fields": [
        {"name": "name", "label": "姓名", "type": "text"},
        {"name": "date", "label": "日期", "type": "date"},
    ],
}, ctx))
assert r.success, r.error
card = q.get_nowait().data
assert card["kind"] == "form" and len(card["fields"]) == 2
assert card["fields"][1]["type"] == "date"
# invalid: empty fields
assert not asyncio.run(UiCardTool().execute({"kind": "form", "title": "x", "fields": []}, ctx)).success
bus.unsubscribe(q)
print("F2-6 form card OK")

# ── F2-3: file.watch (real fire on create) ──────────────────────────
from packages.executor.tools.file_watch_tool import FileWatchTool
from packages.kernel.watchdog_tools import get_watch_service

with tempfile.TemporaryDirectory() as td:
    target = pathlib.Path(td) / "flag.txt"
    r = asyncio.run(FileWatchTool().execute(
        {"path": str(target), "events": ["created"]}, ctx))
    assert r.success, r.error
    svc = get_watch_service()
    svc.poll_interval = 0.3
    target.write_text("now you see me", encoding="utf-8")
    fired = False
    for _ in range(30):
        time.sleep(0.2)
        svc._poll_once()
        if not svc.status():
            fired = True
            break
    assert fired, "watch never fired after file creation"
    # one-shot: watch list empty after fire
    assert svc.status() == []
print("F2-3 file.watch created-event fire OK (one-shot)")

# ── F2-9: estop sentinel + executor gate wiring ─────────────────────
from packages.kernel import watchdog_tools as wt

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    assert wt.estop_status() == {"active": False}
    st = wt.set_estop(True, reason="batch8-test")
    assert st["active"] is True and st["reason"] == "batch8-test"
    assert wt.is_estopped() is True
    st = wt.set_estop(False)
    assert st["active"] is False
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
src = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "is_estopped" in src and "E-STOP active" in src
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
assert "/estop" in sc
print("F2-9 estop sentinel + executor gate + endpoint OK")

# ── F3-4: daily brief ───────────────────────────────────────────────
from packages.kernel.heartbeat import HeartbeatService

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    hb = HeartbeatService()
    # before 08:00 → no brief (unless hour >= 8 locally — then it fires once)
    b1 = hb._daily_brief()
    b2 = hb._daily_brief()  # same day → None
    assert b2 is None, "daily brief must fire once per day"
    if time.localtime().tm_hour < 8:
        assert b1 is None
    else:
        assert b1 and "今日简报" in b1
    print("F3-4 daily brief once-per-day OK (first:", "fired" if b1 else "waiting for 08:00", ")")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# frontend wiring
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert "speakText" in mt and "voice/tts/audio" in mt and '"form"' in mt
print("frontend TTS button + form renderer OK")

import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-8 CHECKS PASSED")

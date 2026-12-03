# ruff: noqa
"""Offline verification for phase 3: streaming sidecar / empty guard / vision routing / wake word."""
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
    "packages/platform/windows/sidecar_host.py",
    "packages/planner/planner_service.py",
    "packages/vision/image_routing.py",
    "packages/executor/tools/vision_analyze_tool.py",
    "packages/voice/wake_word.py",
    "apps/api_server/routes/voice.py",
    "apps/api_server/main.py",
    "packages/kernel/event_bus.py",
]
for f in FILES:
    ast.parse(open(f, encoding="utf-8").read())
print(f"syntax OK ({len(FILES)} files)")

# ── wake word service ──────────────────────────────────────────────
from packages.voice.wake_word import wake_word_service

st = wake_word_service.status()
assert not st["enabled"]
assert wake_word_service.trigger(source="test") is False  # disabled → ignored
cfg = wake_word_service.configure(enabled=True, phrase="你好小助")
assert cfg["enabled"] and cfg["phrase"] == "你好小助"

# trigger must emit voice.wake onto the bus (subscribe and check)
from packages.kernel.event_bus import get_event_bus

bus = get_event_bus()
q = bus.subscribe("wake-test")
assert wake_word_service.trigger(source="test", transcript="你好小助 帮我写报告", session_id="wake-test")

async def _drain():
    return await asyncio.wait_for(q.get(), timeout=2.0)

evt = asyncio.run(_drain())
assert evt and evt.type.value == "voice.wake", evt
assert evt.data["phrase"] == "你好小助" and "写报告" in evt.data["transcript"]
bus.unsubscribe(q)
wake_word_service.configure(enabled=False)
try:
    wake_word_service.configure(phrase="x")
    raise AssertionError("short phrase must be rejected")
except ValueError:
    pass
print("wake word service: configure/trigger/event/validation OK")

# ── vision routing ─────────────────────────────────────────────────
from packages.vision import image_routing as ir

assert ir.provider_supports_vision("gemini") is True
assert ir.provider_supports_vision("deepseek") is False
providers = ir.available_vision_providers()
names = [n for n, _ in providers]
print("vision providers with keys present:", names or "(none — text mode)")
# without any keys → text mode; with a fake gemini key → native
mode_before = ir.decide_image_input_mode()
os.environ["GEMINI_API_KEY"] = "fake-key-for-test"
try:
    assert ir.decide_image_input_mode() == "native"
    assert "gemini" in [n for n, _ in ir.available_vision_providers()]
finally:
    del os.environ["GEMINI_API_KEY"]
print(f"vision routing mode detection OK (before={mode_before}, with key=native)")

# ── planner empty guard wiring ─────────────────────────────────────
src = open("packages/planner/planner_service.py", encoding="utf-8").read()
assert "empty_responses >= 3" in src and "empty LLM response" in src
print("planner empty-response guard wired OK")

# ── sidecar streaming methods ──────────────────────────────────────
from packages.platform.windows.sidecar_host import IpcServer

srv = IpcServer(http_port=1, http_token="t" * 64, run_nonce="n")
# poll with unknown id → clean E_BAD_REQUEST, not a crash
resp = srv._stream_poll({"v": 1, "id": "x", "method": "http.stream.poll", "params": {"stream_id": "nope"}})
assert resp.get("error", {}).get("code") == "E_BAD_REQUEST", resp
print("sidecar stream poll validation OK:", resp["error"]["code"])

# ── full app imports with new voice route registered ──────────────
import apps.api_server.routes.voice  # noqa: F401
import apps.api_server.main  # registry includes voice now

print("ALL PHASE-3 CHECKS PASSED")

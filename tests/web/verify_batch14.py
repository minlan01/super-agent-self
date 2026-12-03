# ruff: noqa
"""Batch-14 verification: stop/estop UI / SSE fix / heartbeat / schedule / TG / retry-fork-review."""
import os
import pathlib

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent
os.chdir(str(ROOT / "services" / "control-core"))

# ── G1-G6 wiring: source-level verification ─────────────────────────
_src = ROOT / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
ih = open(ROOT / "apps" / "desktop" / "index.html", encoding="utf-8").read()

# G1: stop + estop
assert "toggleEstop" in mt and "estop-btn" in ih, "G1 estop missing"
assert "addTaskActionButtons" in mt and "task-stop-btn" in mt, "G1 stop missing"
assert "/cancel" in mt, "G1 cancel call missing"
print("G1 stop + estop buttons wired OK")

# G2: SSE fix
assert "startKernelSSEStream" in mt and "streamKernelEvents" in mt, "G2 SSE stream missing"
assert '"default"' in mt and "sessions = [sessionId" in mt, "G2 dual session subscribe missing"
assert "EventSource" not in mt or "new EventSource" not in mt, "G2 old EventSource still present"
print("G2 SSE port fix (fetch stream + dual session + Tauri fallback) OK")

# G3: heartbeat activation
assert "/system/heartbeat" in mt and "GET" in mt, "G3 heartbeat ping missing"
print("G3 heartbeat activation ping OK")

# G4: scheduled tasks sidebar
assert "loadScheduledList" in mt and "initSchedulePanel" in mt, "G4 schedule panel missing"
assert "btn-new-schedule" in ih and "scheduled-list" in ih, "G4 DOM missing"
assert "/system/schedule" in mt, "G4 schedule API call missing"
print("G4 scheduled tasks sidebar + new button OK")

# G5: Telegram panel
assert "initTelegramPanel" in mt and "refreshTelegramStatus" in mt, "G5 TG panel missing"
assert "tg-token" in ih and "tg-save" in ih and "tg-pair" in ih, "G5 TG DOM missing"
assert "data-tab-content=\"remote\"" in ih, "G5 remote tab missing"
assert "/system/telegram" in mt, "G5 TG API call missing"
print("G5 Telegram settings panel OK")

# G6: retry + fork + review buttons
assert '"🔄"' in mt and '"🌿"' in mt and '"🔍"' in mt, "G6 buttons missing"
assert "/retry" in mt and "/fork" in mt and "/review/" in mt, "G6 API calls missing"
print("G6 retry + fork + review buttons OK")

# ── live page check (fetch localhost:8765) ──────────────────────────
import httpx

resp = httpx.get("http://localhost:8765/", timeout=10)
html = resp.text
for elem in ("estop-btn", "tg-token", "btn-new-schedule", "tauri-shim", "data-tab=\"remote\""):
    assert elem in html, f"live page missing {elem}"
print("live page has all G1-G5 DOM elements OK")

print("ALL BATCH-14 CHECKS PASSED")

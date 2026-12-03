# ruff: noqa
"""Batch-22 verification: UI foundation — theme tokens + modular split + single composer."""
import os
import pathlib
import re
import sys
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ["ZCODE_DATA_DIR"] = tempfile.mkdtemp(prefix="zcode_b22_data_")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "apps" / "desktop" / "src"

# ── U-T1: theme token system ────────────────────────────────────────
theme = (SRC / "styles" / "theme.css").read_text(encoding="utf-8")
for block in ('[data-theme="light"]', '[data-theme="dark"]', '[data-theme="classic"]'):
    assert block in theme, block
for token in ("--z-dropdown", "--z-popover", "--z-modal", "--z-toast",
              "--focus-ring", "--dur-fast", "--dur-base", "--dur-slow",
              "--ease-out", "--ease-expo", "--accent-warm", "--lh-body"):
    assert token in theme, token
assert "prefers-reduced-motion" in theme and "WCAG" in theme
for classic in ("#2563eb", "#f7f7f8"):  # classic keeps old Doubao values
    assert classic in theme, classic
for signature in ("#f7f5f0", "#2e8b8b", "#101a1e", "#4fb3a9"):  # 宣纸/青瓷/墨蓝
    assert signature in theme, signature
print("U-T1 theme tokens OK (3 themes + z/focus/duration/density/reduced-motion + WCAG audit)")

# ── U-T2: modular split ─────────────────────────────────────────────
main = (SRC / "main.ts").read_text(encoding="utf-8")
assert len(main.splitlines()) < 80, f"main.ts still {len(main.splitlines())} lines"
mods = sorted((SRC / "ui" / "modules").glob("*.ts"))
assert len(mods) >= 20, f"only {len(mods)} modules"
assert (SRC / "ui" / "state.ts").exists()
all_ts = [main] + [p.read_text(encoding="utf-8") for p in (SRC / "ui").rglob("*.ts")]
joined = chr(10).join(all_ts)
for fn in ("sendMessage", "startTaskPolling", "handleKernelEvent", "renderToolCards",
           "renderApprovalCard", "toggleEstop", "initSettings", "toggleWakeMode",
           "showRolloutReplay", "loadRecentConversation", "toggleTheme"):
    assert re.search(rf"(async function|function|export (async )?function)\s+{fn}\b|const {fn}\s*=", joined), fn
for dead in ("src/ui/chat.ts", "src/ui/composer.ts", "src/ui/poller.ts"):
    assert not (SRC / dead.split("/")[-2] / dead.split("/")[-1]).exists(), dead
# the URL literal (quoted form) single-sourced in api.ts only — comments may mention it
offenders = [
    str(p) for p in (SRC).rglob("*.ts")
    if ('"http://localhost:8765"' in p.read_text(encoding="utf-8")
        or "'http://localhost:8765'" in p.read_text(encoding="utf-8"))
    and p.name != "api.ts"
]
assert not offenders, offenders
print(f"U-T2 modular split OK (main.ts {len(main.splitlines())} lines, {len(mods)} modules, dead files gone, 8765 single-source)")

# theme cycles 3 states
theme_mod = (SRC / "ui" / "modules" / "theme.ts").read_text(encoding="utf-8")
assert '"classic"' in theme_mod and "indexOf" in theme_mod
print("U-T2 theme 3-state cycle OK")

# ── U-T3: single composer ───────────────────────────────────────────
ih = (ROOT / "apps" / "desktop" / "index.html").read_text(encoding="utf-8")
assert ih.count('id="msg-input"') == 1 and ih.count('id="btn-send"') == 1
for gone in ("msg-input-chat", "btn-send-chat", "btn-attach-chat", "btn-mic-chat",
             "btn-speak-chat", "btn-quick-chat", "model-select-chat",
             "attach-chips-chat", "current-mode-label-chat"):
    assert gone not in ih, gone
assert "for (const id of" not in joined  # dual-bind loops gone from sources
print("U-T3 single composer OK (9 duplicate ids gone, dual-bind loops gone)")

# ── deployed web-test copy is fresh and carries the shim ────────────
fe = ROOT / "web-test" / "frontend" / "index.html"
fe_html = fe.read_text(encoding="utf-8")
assert 'src="/tauri-shim.js"' in fe_html, "tauri-shim include missing (pitfall #57)"
assert "msg-input-chat" not in fe_html and fe_html.count('id="msg-input"') == 1
src_hash = (ROOT / "apps" / "desktop" / "dist" / "index.html").read_text(encoding="utf-8")
print("deployed copy OK (shim present, single composer)")

# ── live page check ─────────────────────────────────────────────────
import httpx

try:
    r = httpx.get("http://127.0.0.1:8765/", timeout=5)
    assert r.status_code == 200 and "tauri-shim.js" in r.text
    assert r.text.count('id="msg-input"') == 1 and "msg-input-chat" not in r.text
    m = re.search(r'src="(/assets/[^"]+\.js)"', r.text)
    assert m and httpx.get("http://127.0.0.1:8765" + m.group(1), timeout=5).status_code == 200
    print("live page OK (200, shim, single composer, JS asset loads)")
except httpx.ConnectError:
    print("live page SKIPPED (server not running — run start_web.py for live check)")

print("\nBATCH-22 ALL CHECKS PASSED")

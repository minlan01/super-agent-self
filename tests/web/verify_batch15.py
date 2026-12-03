# ruff: noqa
"""Batch-15 verification: conversations / notifications / About / slots+templates UI."""
import httpx

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
os = __import__("os")

# ── Source-level wiring ─────────────────────────────────────────────
_src = ROOT / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
ih = open(ROOT / "apps" / "desktop" / "index.html", encoding="utf-8").read()
mp = open(ROOT / "services" / "control-core" / "apps" / "api_server" / "main.py", encoding="utf-8").read()

# G7: conversations
assert "conversations" in mp and "_DESKTOP_ROUTE_REGISTRY" in mp, "G7 route not registered"
assert "loadRecentConversation" in mt and "currentConversationId" in mt, "G7 frontend missing"
print("G7 conversations route + restore wiring OK")

# G8: About honestification
assert "about-version" in ih and "about-tools" in ih, "G8 About DOM missing"
assert "/health" in mt and "about-version" in mt, "G8 dynamic version missing"
assert "63" in ih, "G8 tool count not updated"
print("G8 About dynamic version + 63 tools OK")

# G9: notifications
assert "notifications" in mp, "G9 route not registered"
assert "toggleNotificationPanel" in mt and "notif-panel" in mt, "G9 panel missing"
assert "mark-all-read" in mt, "G9 mark-all-read missing"
print("G9 notification center + bell dropdown OK")

# G10: capabilities
assert "slot-doc" in ih and "slot-generate" in ih and "slot-list" in ih, "G10 slot DOM missing"
assert "template-list" in ih and "refreshTemplateList" in mt, "G10 template UI missing"
assert "api-slots/generate" in mt, "G10 generate call missing"
assert "data-tab=\"capabilities\"" in ih, "G10 capabilities tab missing"
print("G10 API slots + templates UI OK")

# ── Live endpoint check ─────────────────────────────────────────────
with httpx.Client(base_url="http://localhost:8765", timeout=15) as c:
    tok = c.post("/api/v1/auth/login", json={"username": "smoketest2", "password": "smoke-test-123"}).json()["data"]["token"]
    h = {"Authorization": f"Bearer {tok}"}
    conv = c.get("/api/v1/conversations?limit=2", headers=h)
    assert conv.status_code == 200, f"conversations {conv.status_code}"
    notif = c.get("/api/v1/notifications?limit=2", headers=h)
    assert notif.status_code == 200, f"notifications {notif.status_code}"
    page = httpx.get("http://localhost:8765/", timeout=10).text
    for elem in ("slot-doc", "template-list", "capabilities", "about-version", "tauri-shim"):
        assert elem in page, f"page missing {elem}"
    print("live endpoints (conversations+notifications 200) + page 5 elements OK")

print("ALL BATCH-15 CHECKS PASSED")

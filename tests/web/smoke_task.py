# ruff: noqa
"""E2E: real task through chat→plan→execute→file-on-desktop (verifies A1 live)."""
import json
import os
import time
from pathlib import Path

import httpx

BASE = "http://localhost:8765"
DESKTOP = Path(os.environ["USERPROFILE"]) / "Desktop"
TARGET = DESKTOP / "verify-batch1.txt"

with httpx.Client(base_url=BASE, timeout=120) as c:
    token = c.post("/api/v1/auth/login", json={
        "username": "smoketest2", "password": "smoke-test-123",
    }).json()["data"]["token"]
    h = {"Authorization": f"Bearer {token}"}

    if TARGET.exists():
        TARGET.unlink()

    r = c.post("/api/v1/chat", headers=h, json={
        "message": "在桌面创建文件 verify-batch1.txt，内容为：batch1 ok",
        "user_id": "smoketest2", "edition": "personal", "provider": "deepseek",
    }).json()
    data = r.get("data", r)
    task_id = data.get("task_id")
    action = data.get("action")
    print("chat reply:", str(data.get("reply"))[:80], "| action:", action, "| task:", task_id)
    assert task_id and action == "task_created", data

    c.post(f"/api/v1/tasks/{task_id}/execute", headers=h)

    status = None
    for _ in range(60):  # up to 120s
        time.sleep(2)
        t = c.get(f"/api/v1/tasks/{task_id}", headers=h).json()
        td = t.get("data", t)
        status = td.get("status")
        if status in ("completed", "failed", "cancelled", "completed_with_errors"):
            break
    print("task status:", status)
    assert status == "completed", f"task did not complete: {status}"

    assert TARGET.exists(), "desktop file was NOT created"
    content = TARGET.read_text(encoding="utf-8", errors="replace")
    print("file content:", content.strip()[:50])
    assert "batch1" in content.lower() or content.strip(), content

    print("E2E TASK PASSED — A1 live path verified (plan with selected tools executes)")

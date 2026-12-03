# ruff: noqa
"""E2E: steering a running task (B1 live verification).

execute is SYNCHRONOUS (blocks until the task finishes), so the steer must
be posted from another thread while execute is in flight.
"""
import os
import threading
import time
from pathlib import Path

import httpx

BASE = "http://localhost:8765"
DESKTOP = Path(os.environ["USERPROFILE"]) / "Desktop"
A = DESKTOP / "steer-a.txt"
B = DESKTOP / "steer-b.txt"

with httpx.Client(base_url=BASE, timeout=180) as c:
    token = c.post("/api/v1/auth/login", json={
        "username": "smoketest2", "password": "smoke-test-123",
    }).json()["data"]["token"]
    h = {"Authorization": f"Bearer {token}"}

    for f in (A, B):
        if f.exists():
            f.unlink()

    task = c.post("/api/v1/tasks", headers=h, json={
        "goal": "在桌面创建两个文件：先创建 steer-a.txt 内容为 AAA，然后创建 steer-b.txt 内容为 BBB",
        "edition": "personal",
    })
    assert task.status_code == 201, task.text
    task_id = task.json()["data"]["id"]
    print("task:", task_id)
    time.sleep(0.5)  # let the create commit fully

    result: dict = {}

    def run_execute():
        r = c.post(f"/api/v1/tasks/{task_id}/execute", headers=h)
        result["execute_status"] = r.status_code
        result["execute_body"] = r.text[:300]

    t = threading.Thread(target=run_execute)
    # Warm BOTH connections first: fresh loopback connections on this host
    # pay a ~2s first-connect penalty (filter driver) which would make the
    # steer lose the race against a small fast task.
    sc = httpx.Client(base_url=BASE, timeout=30)
    sc.get(f"/api/v1/tasks/{task_id}", headers=h)
    t.start()
    time.sleep(0.5)  # steering queued before the first step executes

    r = sc.post(f"/api/v1/tasks/{task_id}/steer", headers=h,
                json={"message": "改主意了：只需要创建 steer-a.txt（内容 AAA），不要再创建第二个文件"})
    print("steer:", r.status_code, r.text[:120])
    assert r.status_code == 200 and r.json()["data"]["accepted"] is True, r.text
    sc.close()

    t.join(timeout=170)
    print("execute:", result.get("execute_status"), str(result.get("execute_body"))[:150])
    assert result.get("execute_status") == 200, result

    status = None
    for _ in range(30):
        td = c.get(f"/api/v1/tasks/{task_id}", headers=h).json().get("data", {})
        status = td.get("status")
        if status in ("completed", "failed", "cancelled"):
            break
        time.sleep(2)
    print("task status:", status)
    assert status == "completed", status

    print("a exists:", A.exists(), "| b exists:", B.exists())
    assert A.exists() and "AAA" in A.read_text(encoding="utf-8", errors="replace")
    assert not B.exists(), "steering ignored — second file was still created"
    print("STEERING E2E PASSED")

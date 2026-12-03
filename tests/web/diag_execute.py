# ruff: noqa
"""Diagnose: does the server respond to GETs while execute is in flight?"""
import threading
import time

import httpx

BASE = "http://localhost:8765"

with httpx.Client(base_url=BASE, timeout=180) as c:
    token = c.post("/api/v1/auth/login", json={
        "username": "smoketest2", "password": "smoke-test-123",
    }).json()["data"]["token"]
    h = {"Authorization": f"Bearer {token}"}

    task = c.post("/api/v1/tasks", headers=h, json={
        "goal": "在桌面创建 diag-1.txt 内容为 D1，然后创建 diag-2.txt 内容为 D2，最后创建 diag-3.txt 内容为 D3",
        "edition": "personal",
    })
    task_id = task.json()["data"]["id"]
    print("task:", task_id, flush=True)
    time.sleep(0.5)

    def run_execute():
        r = c.post(f"/api/v1/tasks/{task_id}/execute", headers=h)
        print(f"[{time.time():.1f}] execute done: {r.status_code}", flush=True)

    threading.Thread(target=run_execute).start()
    time.sleep(0.3)

    # independent client polling while execute runs
    with httpx.Client(base_url=BASE, timeout=10) as sc:
        for i in range(40):
            t0 = time.time()
            try:
                r = sc.get(f"/api/v1/tasks/{task_id}", headers=h)
                status = r.json().get("data", {}).get("status")
                print(f"[{t0:.1f}] poll#{i} HTTP {r.status_code} status={status} ({time.time()-t0:.2f}s)", flush=True)
                if status in ("completed", "failed"):
                    break
            except Exception as e:
                print(f"[{t0:.1f}] poll#{i} ERROR {type(e).__name__} ({time.time()-t0:.2f}s)", flush=True)
            time.sleep(0.3)

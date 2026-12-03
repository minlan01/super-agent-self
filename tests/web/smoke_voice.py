# ruff: noqa
"""Live smoke for the voice wake-word API."""
import httpx

BASE = "http://localhost:8765"

with httpx.Client(base_url=BASE, timeout=30) as c:
    token = c.post("/api/v1/auth/login", json={
        "username": "smoketest2", "password": "smoke-test-123",
    }).json()["data"]["token"]
    h = {"Authorization": f"Bearer {token}"}

    r = c.get("/api/v1/voice/wake-word", headers=h).json()
    print("status(before):", r["data"])
    assert r["success"] and not r["data"]["enabled"]

    r = c.post("/api/v1/voice/wake-word", headers=h, json={
        "action": "enable", "phrase": "小助手",
    }).json()
    print("enable:", r["data"])
    assert r["data"]["enabled"] and r["data"]["phrase"] == "小助手"

    r = c.post("/api/v1/voice/wake-word", headers=h, json={
        "action": "trigger", "transcript": "小助手 今天天气如何",
        "session_id": "smoketest2",
    }).json()
    print("trigger:", r["data"])
    assert r["data"]["triggered"] is True

    r = c.post("/api/v1/voice/wake-word", headers=h, json={
        "action": "disable",
    }).json()
    assert not r["data"]["enabled"]
    print("disable OK")
    print("VOICE WAKE API SMOKE PASSED")

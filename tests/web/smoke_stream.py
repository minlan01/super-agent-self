# ruff: noqa
"""HTTP smoke test for the streaming chat + preference persistence (web-test)."""
import json
import os
import sys

import httpx

BASE = "http://localhost:8765"

with httpx.Client(base_url=BASE, timeout=120) as c:
    # login
    r = c.post("/api/v1/auth/login", json={"username": "smoketest2", "password": "smoke-test-123"})
    r.raise_for_status()
    token = r.json()["data"]["token"]
    headers = {"Authorization": f"Bearer {token}"}
    print("login OK, token acquired")

    # 1. streaming info query — expect multiple llm.token events
    events = []
    full_text = ""
    with c.stream(
        "POST", "/api/v1/chat/stream",
        headers=headers,
        json={"message": "用一句话介绍你自己", "user_id": "smoketest2",
              "edition": "personal", "provider": "deepseek"},
    ) as resp:
        print("stream HTTP", resp.status_code)
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload == "[DONE]":
                    events.append("[DONE]")
                    continue
                try:
                    evt = json.loads(payload)
                except Exception:
                    continue
                events.append(evt.get("type"))
                if evt.get("type") == "llm.token":
                    full_text += evt["data"]["token"]
    from collections import Counter
    counts = Counter(events)
    print("event counts:", dict(counts))
    print("token events:", counts.get("llm.token", 0))
    print("reply head:", full_text[:80].replace("\n", " "))
    assert counts.get("llm.token", 0) > 1, "expected multiple token events (real streaming)"
    assert "[DONE]" in events
    print("STREAMING OK")

    # 2. preference via stream — must be actually saved (chat.reply + USER.md)
    events2 = []
    with c.stream(
        "POST", "/api/v1/chat/stream",
        headers=headers,
        json={"message": "记住我喜欢喝拿铁咖啡", "user_id": "smoketest2",
              "edition": "personal", "provider": "deepseek"},
    ) as resp:
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if line.startswith("data: ") and line[6:] != "[DONE]":
                    try:
                        evt = json.loads(line[6:])
                        events2.append(evt)
                    except Exception:
                        pass
    kinds = [e.get("type") for e in events2]
    print("preference events:", kinds)
    reply = next((e["data"]["reply"] for e in events2 if e.get("type") == "chat.reply"), None)
    print("preference reply:", reply)

    data_dir = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode", "memory")
    user_md = os.path.join(data_dir, "USER.md")
    content = open(user_md, encoding="utf-8").read() if os.path.exists(user_md) else ""
    assert "拿铁" in content, f"preference NOT saved to USER.md; file head: {content[:200]!r}"
    print("USER.md saved preference OK")
    print("ALL SMOKE CHECKS PASSED")

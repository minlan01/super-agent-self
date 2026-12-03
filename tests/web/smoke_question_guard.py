# ruff: noqa
"""Verify the question guard: recall questions stream as info, never saved as preference."""
import json
import os

import httpx

BASE = "http://localhost:8765"

with httpx.Client(base_url=BASE, timeout=120) as c:
    r = c.post("/api/v1/auth/login", json={"username": "smoketest2", "password": "smoke-test-123"})
    token = r.json()["data"]["token"]
    headers = {"Authorization": f"Bearer {token}"}

    events, full = [], ""
    with c.stream(
        "POST", "/api/v1/chat/stream", headers=headers,
        json={"message": "我喜欢什么编程语言？", "user_id": "smoketest2",
              "edition": "personal", "provider": "deepseek"},
    ) as resp:
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line.startswith("data: ") or line[6:] == "[DONE]":
                    continue
                try:
                    evt = json.loads(line[6:])
                except Exception:
                    continue
                events.append(evt.get("type"))
                if evt.get("type") == "llm.token":
                    full += evt["data"]["token"]
    print("events:", events)
    print("answer head:", full[:120].replace("\n", " "))
    assert "llm.token" in events, "question should stream as info intent"
    user_md = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode", "memory", "USER.md")
    content = open(user_md, encoding="utf-8").read()
    assert "什么编程语言" not in content, "question leaked into USER.md as fake preference!"
    print("QUESTION GUARD OK — streamed as info, no USER.md pollution")

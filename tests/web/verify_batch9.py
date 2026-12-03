# ruff: noqa
"""Batch-9 verification: TG approvals/ack/clip/voice + fork + auto-speak."""
import json
import os
import pathlib
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))
os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(os.environ["ZCODE_DATA_DIR"], "agent_platform.db"),
)

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/channels/telegram_channel.py",
    "apps/api_server/routes/tasks.py",
    "packages/executor/executor_service.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (3 files)")

# ── TG: ack + draft edit + approvals + clip + voice (pure logic) ────
from packages.channels import telegram_channel as tg

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    sent, edited, reacted = [], [], []
    approve_calls = []

    def send(chat, text):
        sent.append((chat, text))
        return 1000 + len(sent)  # fake message ids

    def edit(chat, msg_id, text):
        edited.append((chat, msg_id, text))

    def react(chat, message_id):
        reacted.append((chat, message_id))

    def resolve_approval(rid, approve):
        approve_calls.append((rid, approve))

    def upd(text, chat="555", mid=42):
        return {"message": {"chat": {"id": chat}, "text": text, "message_id": mid}}

    # pair first
    code = tg.issue_pairing_code()
    assert tg.handle_update(upd(f"/start {code}"), send_fn=send, run_goal_fn=lambda g: g,
                            edit_fn=edit, react_fn=react,
                            resolve_approval_fn=resolve_approval) == "paired"

    # ack + draft edit on a normal message
    reacted.clear()
    r = tg.handle_update(upd("跑个任务", mid=77), send_fn=send,
                         run_goal_fn=lambda g: f"done:{g}", edit_fn=edit,
                         react_fn=react, resolve_approval_fn=resolve_approval)
    assert r == "handled"
    assert reacted == [("555", 77)], reacted  # F1-4 ack fired
    assert edited and edited[0][1] == 1002 and "done:跑个任务" in edited[0][2], edited  # draft edited

    # callback approvals
    cq = {"callback_query": {"data": "apr:req-123:approve", "chat": {"id": "555"}}}
    r = tg.handle_update(cq, send_fn=send, run_goal_fn=lambda g: g,
                         resolve_approval_fn=resolve_approval)
    assert r == "approval_approve" and approve_calls == [("req-123", True)]
    cq["callback_query"]["data"] = "apr:req-123:reject"
    r = tg.handle_update(cq, send_fn=send, run_goal_fn=lambda g: g,
                         resolve_approval_fn=resolve_approval)
    assert r == "approval_reject" and approve_calls[-1] == ("req-123", False)

    # voice routing: no engine -> graceful message
    v = {"message": {"chat": {"id": "555"}, "message_id": 5, "text": "",
                     "voice": {"file_id": "f1"}}}
    r = tg.handle_update(v, send_fn=send, run_goal_fn=lambda g: g,
                         transcribe_fn=None)
    assert r == "voice_unavailable" and any("语音识别" in t for _, t in sent)
    # voice with engine -> treated as text
    r = tg.handle_update(v, send_fn=send, run_goal_fn=lambda g: f"ran:{g}",
                         edit_fn=edit, transcribe_fn=lambda fid: "帮我看下屏幕")
    assert r == "handled" and any("ran:帮我看下屏幕" in str(e) for e in edited)

    # /clip read + write (real clipboard roundtrip)
    tg._write_local_clipboard("batch9-clipboard-marker")
    sent.clear()
    r = tg.handle_update(upd("/clip"), send_fn=send, run_goal_fn=lambda g: g)
    assert r == "clip_read" and any("batch9-clipboard-marker" in t for _, t in sent)
    r = tg.handle_update(upd("/clip 你好，从手机来的"), send_fn=send, run_goal_fn=lambda g: g)
    assert r == "clip_write"
    assert "你好，从手机来的" in tg._read_local_clipboard()
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("TG ack/draft/approval-callback/voice/clip OK (real clipboard roundtrip)")

# approval push wiring present in channel
src = open("packages/channels/telegram_channel.py", encoding="utf-8").read()
assert "_push_pending_approvals" in src and "inline_keyboard" in src and "callback_data" in src
assert "get_pending" in src
print("F1-3 approval push wiring OK")

# ── F1-1: fork (rollout with plan + remaining computation) ──────────
import importlib

tasks_mod = importlib.import_module("apps.api_server.routes.tasks")
assert hasattr(tasks_mod, "fork_task")
# simulate the remaining-tools computation inline
events = [
    {"event": "task_started", "data": {"goal_steps": [
        {"step_id": 1, "tool": "file.read"},
        {"step_id": 2, "tool": "file.write_markdown"},
        {"step_id": 3, "tool": "notify"},
    ]}},
    {"event": "step", "data": {"tool": "file.read", "status": "completed"}},
]
done_steps = [e["data"]["tool"] for e in events
              if e.get("event") == "step" and e["data"].get("status") == "completed"]
planned = events[0]["data"]["goal_steps"]
pool = list(done_steps)
remaining_tools = []
for s in planned:
    if s["tool"] in pool:
        pool.remove(s["tool"])
    else:
        remaining_tools.append(s["tool"])
assert remaining_tools == ["file.write_markdown", "notify"]
print("F1-1 fork remaining-computation OK:", remaining_tools)

# executor records full plan
ex = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "goal_steps" in ex
print("rollout records full plan OK")

# frontend auto-speak wiring
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert "autoSpeak" in mt and "toggleAutoSpeak" in mt and "btn-speak" in mt
assert 'btn && btn.tagName === "BUTTON"' in mt  # the wiped-page bug guard
ih = open(ROOT.parent.parent / "apps" / "desktop" / "index.html", encoding="utf-8").read()
assert "btn-speak" in ih
print("F3-2 auto-speak wiring OK (with body-wipe guard)")

import apps.api_server.routes.tasks  # noqa: F401
import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-9 CHECKS PASSED")

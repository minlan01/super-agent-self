# ruff: noqa
"""Batch-4 verification: cron governance / daemon / ui-context."""
import asyncio
import os
import pathlib

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/cron/jobs.py",
    "packages/cron/scheduler.py",
    "packages/platform/windows/daemon.py",
    "apps/api_server/routes/system_config.py",
    "apps/api_server/routes/chat.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (5 files)")

# ── B4/B6: cron failure governance ─────────────────────────────────
from packages.cron.jobs import CronJob, JobStore
from packages.cron.scheduler import CronScheduler

import tempfile as _tf4

_td4 = _tf4.TemporaryDirectory()
store = JobStore(path=os.path.join(_td4.name, "jobs.json"))  # isolated store
job = CronJob(name="gov-test", schedule="every 1h", goal="fail on purpose",
              edition="personal", auto_disable_threshold=3)
store.add_job(job)

calls = {"n": 0}
def failing_executor(goal, edition):
    calls["n"] += 1
    raise RuntimeError("boom")

sched = CronScheduler.__new__(CronScheduler)
sched.job_store = store
sched.executor_fn = failing_executor
sched._errors_lock = __import__("threading").Lock()
sched._job_errors = {}
sched._deliver = lambda *a, **k: None  # silence delivery in test

for i in range(3):
    r = sched._execute_job(store.get_job(job.id))
    assert r["status"] == "failed", r
j = store.get_job(job.id)
assert j.consecutive_failures == 3 and j.auto_disabled and not j.enabled, j.to_dict()
assert not j.is_due(), "auto-disabled job must not be due"
print("B4 auto-disable after 3 consecutive failures OK")

# success resets the counter
j2 = CronJob(name="gov-ok", schedule="every 1h", goal="ok", edition="personal",
             consecutive_failures=2)
store.add_job(j2)
sched.executor_fn = lambda goal, edition: "done"
r = sched._execute_job(store.get_job(j2.id))
assert r["status"] == "completed", r
assert store.get_job(j2.id).consecutive_failures == 0
print("B4 failure counter reset on success OK")

# notify_on_success field + delivery split markers in source
src = open("packages/cron/scheduler.py", encoding="utf-8").read()
assert "notify_on_success" in src and "_deliver" in src and "已自动停用" in src
print("B6 delivery split wired OK")

# ── C2: daemon (HKCU Run key, reversible test) ─────────────────────
from packages.platform.windows import daemon as dm

st = dm.daemon_status()
print("daemon before:", st)
installed = dm.install_daemon("superself-selftest-command")
assert installed["installed"] and "superself-selftest-command" in installed["command"]
removed = dm.remove_daemon()
assert not removed["installed"]
print("daemon install/remove/status OK (test value cleaned up)")

# endpoints registered
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
assert "/daemon" in sc and "DaemonRequest" in sc
print("daemon endpoints OK")

# ── E1: ui_context ─────────────────────────────────────────────────
from apps.api_server.routes.chat import ChatRequest, _ui_context_line

body = ChatRequest(message="hi", ui_context={"mode": "chat", "view": "welcome", "model": "deepseek"})
line = _ui_context_line(body)
assert "[UI context]" in line and "mode=chat" in line and "view=welcome" in line, line
assert _ui_context_line(ChatRequest(message="hi")) == ""
print("E1 ui_context line OK:", line.strip()[:80])

src = open("apps/api_server/routes/chat.py", encoding="utf-8").read()
assert src.count("_ui_context_line(body)") >= 2  # stream + non-stream injections
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
at = open(ROOT.parent.parent / "apps" / "desktop" / "src" / "ui" / "api.ts", encoding="utf-8").read()
assert "currentUiContext" in mt and "ui_context" in mt and "uiContext" in at
print("E1 frontend wiring OK")

import apps.api_server.routes.chat  # noqa: F401

print("ALL BATCH-4 CHECKS PASSED")

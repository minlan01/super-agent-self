# ruff: noqa
"""Batch-12 verification: stream trigger / LLM heartbeat / offline wake / QA probe / delivery verify."""
import asyncio
import os
import pathlib
import tempfile
import time

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import json

import ast

for f in [
    "packages/cron/jobs.py",
    "packages/cron/scheduler.py",
    "packages/kernel/heartbeat.py",
    "packages/voice/wake_word.py",
    "packages/agent_core/context_compressor.py",
    "packages/executor/executor_service.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (6 files)")

# ── F1-2: on-stream schedule parsing + real fire ────────────────────
from packages.cron.jobs import CronJob, JobStore, _parse_schedule

parsed = _parse_schedule(r"on-stream: ERROR.* | powershell -NoProfile -Command Write-Output 'ERROR: boom'")
assert parsed["type"] == "on_stream" and parsed["pattern"] == "ERROR.*", parsed
assert "powershell" in parsed["command"]
# bad regex → falls through to unknown
bad = _parse_schedule("on-stream: [invalid | echo x")
assert bad["type"] != "on_stream", bad

from packages.cron.scheduler import CronScheduler

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    store = JobStore(path=os.path.join(td, "jobs.json"))
    sched = CronScheduler.__new__(CronScheduler)
    sched.job_store = store
    sched.executor_fn = lambda g, e: "stream-job-ran"
    sched._errors_lock = __import__("threading").Lock()
    sched._job_errors = {}
    sched._max_tracked_jobs = 100
    sched._watch_states = {}
    sched._stream_threads = {}
    sched._deliver = lambda *a, **k: None
    fired = []
    sched._execute_job = lambda j: (fired.append(j.name), {"status": "completed"}) and None

    job = CronJob(
        name="log-watch",
        schedule="on-stream: TRIGGER_NOW | cmd /c echo TRIGGER_NOW_line & timeout /t 8 >nul",
        goal="log alert", edition="personal",
    )
    store.add_job(job)
    sched.tick()  # spawns the watcher thread
    assert job.id in sched._stream_threads, "watcher not spawned"
    deadline = time.time() + 20
    while time.time() < deadline and not fired:
        time.sleep(0.5)
    assert fired == ["log-watch"], f"on-stream never fired: {fired}"
    assert job.id not in sched._stream_threads  # cleaned after fire
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("F1-2 on-stream spawn/regex-fire/one-shot OK")

# ── F1-5: LLM heartbeat knobs (no LLM call — offline state mechanics) ─
from packages.kernel.heartbeat import HeartbeatService

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    hb = HeartbeatService()
    hb._state["last_brief_date"] = time.strftime("%Y-%m-%d")  # isolate brief
    # set_tick_interval + TTL decay back to base
    hb.configure(interval_min=30)  # base=30
    assert hb.set_tick_interval(120, ttl=2)
    assert hb._state["interval_min"] == 2  # 120s = 2min
    hb._tick_ttl_decay()  # ttl 2→1
    assert hb._state["interval_min"] == 2
    hb._tick_ttl_decay()  # ttl 1→0 → revert
    assert hb._state["interval_min"] == 30, hb._state
    # llm_mode flag persists
    hb.configure(llm_mode=True)
    saved = json.loads((pathlib.Path(td) / "heartbeat.json").read_text())
    assert saved["llm_mode"] is True and saved["tick_ttl"] == 0
    # llm_mode on but no findings → no LLM path (silent), state intact
    r = hb.beat(force=True)
    assert r["silent"] is True, r
    # _llm_directed_brief degrades offline: either (None,0) on failure,
    # or real LLM text with parsed tick — both acceptable without network
    text, tick = hb._llm_directed_brief(["测试发现"])
    assert tick == 0 or (text is not None), (text, tick)
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("F1-5 tick TTL/llm_mode/offline-fallback OK")

# ── F1-8: offline wake engine detection (graceful) ──────────────────
from packages.voice.wake_word import detect_offline_engine, wake_word_service

eng = detect_offline_engine()
print("offline engines:", eng)
assert "openwakeword" in eng and "available" in eng
if not eng["available"]:
    assert "pip install" in eng["install_hint"]
st = wake_word_service.status()
assert "offline_engines" in st
print("F1-8 offline engine probe + status surface OK")

# ── F2-12: QA probe (substring fast path + stub-no-router pass) ─────
from packages.agent_core.context_compressor import ContextCompressor
from packages.llm_gateway.base import LLMMessage


class _StubNoRouter(ContextCompressor):
    def __init__(self):
        self.provider_router = None  # stub: no LLM available

    async def _generate_summary(self, msgs):
        return "stub"


stub = _StubNoRouter()
assert asyncio.run(stub._qa_probe("anything", None)) is True  # no goal
assert asyncio.run(stub._qa_probe("goal inside: buy milk today", "buy milk today")) is True  # substring hit
assert asyncio.run(stub._qa_probe("irrelevant", "buy milk today")) is True  # no router → pass
src = open("packages/agent_core/context_compressor.py", encoding="utf-8").read()
assert "QA probe failed" in src and "_qa_probe" in src
print("F2-12 QA probe fast-paths OK")

# ── F2-11: delivery verification ────────────────────────────────────
from packages.executor.executor_service import ExecutorService

es = ExecutorService.__new__(ExecutorService)

with tempfile.TemporaryDirectory() as td:
    good = pathlib.Path(td) / "out.txt"
    good.write_text("内容包含 BATCH12 标记 ok", encoding="utf-8")

    class _FakeTask:
        goal = "在桌面创建文件，内容包含 BATCH12"

    class _FakeRA:
        @staticmethod
        def run(func, *a, **k):
            return _FakeTask()

    # async fake ra — _verify_delivery awaits ra(...)
    class _FakeRAAsync:
        def __call__(self, func, *a, **k):
            class _Fut:
                def __await__(self):
                    return iter(())  # never used — we make ra awaitable via async fn below
            raise NotImplementedError

    async def fake_ra(func, *a, **k):
        return _FakeTask()

    r = asyncio.run(es._verify_delivery("t12", [
        {"artifacts": [str(good)]},
    ], fake_ra))
    assert r and r["passed"], r  # exists + contains clause satisfied

    missing = str(pathlib.Path(td) / "gone.txt")
    r = asyncio.run(es._verify_delivery("t12", [
        {"artifacts": [missing]},
    ], fake_ra))
    assert r and not r["passed"] and any("missing" in i for i in r["issues"]), r
    r = asyncio.run(es._verify_delivery("t12", [{"artifacts": []}], fake_ra))
    assert r is None  # no artifacts → skip
print("F2-11 delivery verify pass/fail/none OK")

import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-12 CHECKS PASSED")

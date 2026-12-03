# ruff: noqa
"""Batch-16 verification: stalled recovery / skill lifecycle / cost tracker."""
import asyncio
import json
import os
import pathlib
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/kernel/stalled_recovery.py",
    "packages/kernel/skill_lifecycle.py",
    "packages/kernel/cost_tracker.py",
    "packages/kernel/heartbeat.py",
    "packages/executor/executor_service.py",
    "packages/llm_gateway/provider_router.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (7 files)")

# ── N1: stalled recovery (stage computation + scan wiring) ──────────
from packages.kernel.stalled_recovery import _stage_for, _get_stalled_tasks, STAGE1_RETRY_S, STAGE4_ROLLBACK_S

assert _stage_for(100) == 0  # below threshold
assert _stage_for(STAGE1_RETRY_S) == 1
assert _stage_for(STAGE1_RETRY_S + 10) == 1
assert _stage_for(400) == 2
assert _stage_for(560) == 3
assert _stage_for(730) == 4
assert _stage_for(9999) == 4
# scan runs without crash even with empty DB
stalled = _get_stalled_tasks()
assert isinstance(stalled, list)
print("N1 stage computation + scan OK (stages 0-4)")

# ── N2: skill lifecycle (full cycle) ─────────────────────────────────
from packages.kernel import skill_lifecycle as sl
from packages.kernel import rollout as ro

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    # create a rollout for extraction
    ro.append("skill-task-1", "task_started", {"goal_steps": [
        {"step_id": 1, "tool": "web.search"},
        {"step_id": 2, "tool": "file.write_markdown"},
        {"step_id": 3, "tool": "file.export"},
    ]})
    for t in ("web.search", "file.write_markdown", "file.export"):
        ro.append("skill-task-1", "step", {"tool": t, "status": "completed"})
    ro.append("skill-task-1", "task_finished", {"results": 3})

    # extract candidate
    cand = sl.extract_from_rollout("skill-task-1", "每日新闻摘要并导出 PDF")
    assert cand and cand["tool_pattern"] == ["web.search", "file.write_markdown", "file.export"]
    assert cand["source"] == "auto_extract"

    # appears in candidates list
    lc = sl.list_lifecycle()
    assert len(lc["candidates"]) == 1

    # approve → stable
    stable = sl.approve_candidate(cand["id"])
    assert stable and stable["success_count"] == 0
    lc = sl.list_lifecycle()
    assert len(lc["candidates"]) == 0 and len(lc["stable"]) == 1

    # record outcomes: 3 consecutive failures → auto-demote
    lc2 = sl.list_lifecycle()
    stable_entry = lc2["stable"][0] if lc2["stable"] else None
    skill_name = stable_entry.get("goal", "")[:30].replace(" ", "_") if stable_entry else ""
    for i in range(3):
        r = sl.record_skill_outcome(skill_name, success=False)
    lc = sl.list_lifecycle()
    assert len(lc["stable"]) == 0 and len(lc["demoted"]) == 1
    assert "consecutive_failures:3" in lc["demoted"][0]["demote_reason"]
    print("N2 skill lifecycle extract→approve→demote OK")

os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── N3: cost tracker ────────────────────────────────────────────────
from packages.kernel import cost_tracker as ct

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    # record usage
    cost1 = ct.record_usage("deepseek", 1000, 500)
    assert cost1 > 0, f"cost should be positive: {cost1}"
    ct.record_usage("deepseek", 2000, 1000)
    ct.record_usage("glm", 500, 200)

    summary = ct.get_summary()
    assert summary["today_usd"] > 0
    assert "deepseek" in summary["today_by_provider"]
    assert summary["today_by_provider"]["deepseek"]["calls"] == 2
    assert summary["today_by_provider"]["glm"]["calls"] == 1
    assert len(summary["recent_days"]) >= 1

    # credential pool status
    pool = ct.get_credential_pool_status()
    assert "pool" in pool and "deepseek" in pool["pool"]
    print(f"N3 cost tracker OK (today ${summary['today_usd']:.4f}, pool {list(pool['pool'].keys())[:3]})")

os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# endpoints present
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
for frag in ("/skill-lifecycle", "/cost"):
    assert frag in sc, frag
print("N2/N3 endpoints OK")

# heartbeat includes stalled detection
hb = open("packages/kernel/heartbeat.py", encoding="utf-8").read()
assert "stalled_recovery" in hb and "_get_stalled_tasks" in hb
print("heartbeat → stalled recovery wiring OK")

# executor fires skill extraction on success
ex = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "extract_from_rollout" in ex
print("executor → skill extraction wiring OK")

# router records cost
pr = open("packages/llm_gateway/provider_router.py", encoding="utf-8").read()
assert "record_usage" in pr
print("router → cost tracker wiring OK")

import apps.api_server.routes.chat  # noqa: F401

print("ALL BATCH-16 CHECKS PASSED")

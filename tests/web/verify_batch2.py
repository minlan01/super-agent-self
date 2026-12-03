# ruff: noqa
"""Batch-2 verification: steering / always-allow rules / turn diff."""
import asyncio
import os
import pathlib
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

FILES = [
    "packages/kernel/steering.py",
    "packages/policy/allow_rules.py",
    "packages/policy/policy_engine.py",
    "packages/executor/executor_service.py",
    "apps/api_server/routes/tasks.py",
    "apps/api_server/routes/approvals.py",
    "apps/api_server/routes/gateway_approvals.py",
    "packages/agent_core/schemas.py",
    "packages/kernel/event_bus.py",
]
for f in FILES:
    ast.parse(open(f, encoding="utf-8").read())
print(f"syntax OK ({len(FILES)} files)")

# ── B1: steering hub ───────────────────────────────────────────────
from packages.kernel.steering import get_steering_hub

hub = get_steering_hub()
assert hub.post("t1", "别写文件了，改成发通知")
assert hub.post("t1", "用中文")
msgs = hub.drain("t1")
assert len(msgs) == 2 and "通知" in msgs[0].message
assert hub.drain("t1") == []  # drained
src = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "get_steering_hub().drain" in src and "_steering_replan" in src
assert "MAX_STEERING_REPLANS = 3" in src and "redirected" in src
print("B1 steering hub + executor wiring OK")

# ── B2: always-allow rules ─────────────────────────────────────────
from packages.policy import allow_rules as ar

# isolated store in temp dir
tmp = tempfile.mkdtemp()
os.environ["ZCODE_DATA_DIR"] = tmp
ar._rules_path.cache_clear() if hasattr(ar._rules_path, "cache_clear") else None
rule = ar.add_rule("file.write_docx", reason="test")
assert rule and ar.is_always_allowed("file.write_docx")
assert ar.add_rule("file.write_docx") is None  # dedupe
assert not ar.is_always_allowed("shell.execute")
assert ar.remove_rule("file.write_docx") and not ar.is_always_allowed("file.write_docx")
assert not ar.remove_rule("file.write_docx")  # already gone

src_pe = open("packages/policy/policy_engine.py", encoding="utf-8").read()
assert "is_always_allowed(tool_name)" in src_pe and '"high", "critical"' in src_pe
src_ap = open("apps/api_server/routes/approvals.py", encoding="utf-8").read()
assert "always_allow" in src_ap and "allow-rules/list" in src_ap
src_ga = open("apps/api_server/routes/gateway_approvals.py", encoding="utf-8").read()
assert "always_allow" in src_ga
from packages.agent_core.schemas import ApprovalResolve

assert ApprovalResolve.model_fields.get("always_allow") is not None
# restore data dir
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
print("B2 always-allow rules + policy/endpoint wiring OK")

# ── B3: turn diff ──────────────────────────────────────────────────
from packages.kernel import checkpoint as cp
from packages.executor.executor_service import ExecutorService

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    mgr = cp.CheckpointManager()  # reads ZCODE_DATA_DIR
    f = pathlib.Path(td) / "out.txt"
    f.write_text("line1\nline2\n", encoding="utf-8")
    mgr.snapshot("task-diff", "pre write", [str(f)])
    f.write_text("line1\nline2-changed\nline3\n", encoding="utf-8")

    es = ExecutorService.__new__(ExecutorService)
    diff = es._build_turn_diff("task-diff", [str(f)])
    assert diff and diff["files"][0]["file"].endswith("out.txt"), diff
    d = diff["files"][0]["diff"]
    assert "-line2" in d and "+line2-changed" in d and "+line3" in d, d
    print("B3 turn diff OK:", d.replace("\n", " | ")[:80])

os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── events + steer endpoint present ────────────────────────────────
from packages.kernel.event_bus import EventType

assert EventType.TASK_STEERED.value == "task.steered"
assert EventType.TASK_DIFF.value == "task.diff"
src_t = open("apps/api_server/routes/tasks.py", encoding="utf-8").read()
assert "steer_task" in src_t and "SteerRequest" in src_t
print("events + steer endpoint OK")

# imports
import apps.api_server.routes.tasks  # noqa: F401
import apps.api_server.routes.approvals  # noqa: F401
import apps.api_server.routes.gateway_approvals  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-2 CHECKS PASSED")

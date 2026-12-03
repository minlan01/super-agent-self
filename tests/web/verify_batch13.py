# ruff: noqa
"""Batch-13 verification: MoA / background review / templates / smart-routing / write-protect."""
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
    "packages/kernel/task_templates.py",
    "packages/kernel/review_engine.py",
    "apps/api_server/routes/system_config.py",
    "packages/executor/executor_service.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (4 files)")

# ── F3-6: task templates ────────────────────────────────────────────
from packages.kernel import task_templates as tt
from packages.kernel import rollout as ro

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    # create a fake rollout
    ro.append("tpl-task-001", "task_started", {"goal_steps": [
        {"step_id": 1, "tool": "web.search"},
        {"step_id": 2, "tool": "file.write_markdown"},
    ]})
    ro.append("tpl-task-001", "step", {"tool": "web.search", "status": "completed"})
    ro.append("tpl-task-001", "step", {"tool": "file.write_markdown", "status": "completed"})
    ro.append("tpl-task-001", "task_finished", {"results": 2})

    tpl = tt.save_from_rollout("tpl-task-001", "每日简报模板")
    assert tpl and tpl["name"] == "每日简报模板" and len(tpl["steps"]) == 2
    assert tpl["completed_tools"] == ["web.search", "file.write_markdown"]

    templates = tt.list_templates()
    assert len(templates) == 1

    got = tt.get_template("每日简报模板")
    assert got and got["run_count"] == 0

    goal = tt.build_goal(got, {"日期": "2026-08-30"})
    assert "每日简报模板" in goal and "web.search" in goal and "日期=2026-08-30" in goal

    tt.increment_run("每日简报模板")
    assert tt.get_template("每日简报模板")["run_count"] == 1
    assert tt.delete_template("每日简报模板") and tt.list_templates() == []
    assert not tt.delete_template("不存在")
    print("F3-6 templates save/list/build-goal/increment/delete OK")

    # ── F2-10: background review ────────────────────────────────────
    from packages.kernel.review_engine import review_rollout

    report = asyncio.run(review_rollout("tpl-task-001"))
    assert report and report["review"] == "ok" and report["completed"] == 2, report

    # create a suspicious rollout
    ro.append("loop-task", "task_started", {"goal_steps": [{"step_id": i, "tool": "file.read"} for i in range(6)]})
    for i in range(6):
        ro.append("loop-task", "step", {"tool": "file.read", "status": "completed"})
    ro.append("loop-task", "task_finished", {"results": 6})
    report = asyncio.run(review_rollout("loop-task"))
    assert report["review"] == "needs_attention"
    assert any("ran 6 times" in f for f in report["findings"]), report
    print("F2-10 background review ok/loop-detection OK:", report["findings"])

    # ── F1-9: write protection ──────────────────────────────────────
    from packages.kernel.review_engine import protect_directory

    protect_dir = pathlib.Path(td) / "protect_me"
    protect_dir.mkdir()
    test_file = protect_dir / "data.txt"
    test_file.write_text("content", encoding="utf-8")
    assert protect_directory(str(protect_dir), protect=True)
    # verify read-only attribute on the file (0x1 = FILE_ATTRIBUTE_READONLY;
    # icacls-free check via attrib query)
    import subprocess as _sp

    q = _sp.run(["attrib", str(test_file)], capture_output=True, text=True,
                creationflags=0x08000000)
    attr_out = q.stdout.strip()
    assert "R" in attr_out.split(str(test_file))[0].strip(), f"not read-only: {attr_out}"
    # unprotect and verify writable again
    assert protect_directory(str(protect_dir), protect=False)
    assert not (test_file.stat().st_file_attributes & 0x1)
    print("F1-9 write protection toggle OK (real attrib roundtrip)")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F4-2: smart routing enabled ──────────────────────────────────────
import yaml

cfg = yaml.safe_load(open("configs/models.yaml", encoding="utf-8"))
assert cfg["smart_routing"]["enabled"] is True
assert cfg["smart_routing"]["cheap_provider"] == "llamacpp"
print("F4-2 smart routing enabled in config OK")

# ── endpoints present ────────────────────────────────────────────────
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
for frag in ("/templates", "/moa", "/review/", "/write-protect"):
    assert frag in sc, frag
print("F2-8/F2-10/F3-6/F1-9 endpoints OK")

# executor fires review after finalize
ex = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "start_background_review" in ex
print("executor → background review wiring OK")

# ── F2-8 MoA (offline wiring check — actual LLM calls in live test) ──
from packages.kernel.review_engine import moa_generate

src = open("packages/kernel/review_engine.py", encoding="utf-8").read()
assert "asyncio.gather" in src and "synthesis" in src
print("F2-8 MoA parallel+synthesis wiring OK")

import apps.api_server.routes.chat  # noqa: F401
import packages.executor.executor_service  # noqa: F401

print("ALL BATCH-13 CHECKS PASSED")

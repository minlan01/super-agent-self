# ruff: noqa
"""Dev smoke check for guardrails + checkpoint modules (runs offline, no LLM)."""
import os
import pathlib
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")

import ast

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

ast.parse(open("packages/executor/executor_service.py", encoding="utf-8").read())
print("executor_service syntax OK")

import packages.executor.guardrails as g

gr = g.get_guardrails()
gr.record_failure("t1", "shell.execute", {"cmd": "dir"}, "err1")
gr.record_failure("t1", "shell.execute", {"cmd": "dir"}, "err2")
blocked, msg = gr.precheck("t1", "shell.execute", {"cmd": "dir"})
assert blocked and "loop" in (msg or ""), msg
ok, _ = gr.precheck("t1", "shell.execute", {"cmd": "ls"})
assert not ok
assert "shell" in gr.recovery_hint("Shell.Execute")
print("guardrails logic OK:", (msg or "")[:60])

import packages.kernel.checkpoint as cp

with tempfile.TemporaryDirectory() as td:
    m = cp.CheckpointManager(base_dir=pathlib.Path(td) / "ck")
    f = pathlib.Path(td) / "a.txt"
    f.write_text("v1", encoding="utf-8")
    cid = m.snapshot("task-1", "pre write", ["C:/nonexistent", str(f)])
    assert cid, "snapshot failed"
    f.write_text("v2", encoding="utf-8")
    r = m.restore("task-1", cid)
    assert r["success"] and f.read_text(encoding="utf-8") == "v1", r
    lst = m.list_checkpoints("task-1")
    assert len(lst) >= 2, lst  # original + pre-restore safety snapshot
    print("checkpoint snapshot/restore/safety OK:", [c["label"] for c in lst])

import apps.api_server.routes.chat  # regression: chat route still imports
import packages.executor.executor_service as es

print("executor_service imports OK; MAX_REPLANS =", es.MAX_REPLANS)
print("ALL CHECKS PASSED")

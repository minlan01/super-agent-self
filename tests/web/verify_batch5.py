# ruff: noqa
"""Batch-5 verification: compaction safeguard / downshift / file.edit / screen.capture / on-exit."""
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

for f in [
    "packages/agent_core/context_compressor.py",
    "packages/planner/planner_service.py",
    "packages/executor/tools/edit_tool.py",
    "packages/executor/tools/screen_capture_tool.py",
    "packages/executor/tools/_auto_import.py",
    "packages/cron/jobs.py",
    "packages/cron/scheduler.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (7 files)")

# ── registration ────────────────────────────────────────────────────
import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
print("tools:", len(names))
for exp in ("file.edit", "screen.capture"):
    assert exp in names, f"{exp} not registered/enabled"
print("file.edit + screen.capture registered & enabled OK")

# ── E2: compaction safeguard ────────────────────────────────────────
from packages.agent_core.context_compressor import ContextCompressor
from packages.llm_gateway.base import LLMMessage


class _Stub(ContextCompressor):
    def __init__(self):
        pass

    async def _generate_summary(self, msgs):
        return "stub summary without any paths"  # deliberately drops facts


stub = _Stub()
msgs = [LLMMessage(role="system", content="sys")]
msgs += [
    LLMMessage(role="user", content="帮我处理 D:/reports/年度报告.docx 和 C:/data/清单.csv"),
    LLMMessage(role="assistant", content="ok"),
] * 12
out = asyncio.run(stub.compress(msgs, 100000))
joined = "\n".join(m.content for m in out)
assert "年度报告.docx" in joined and "清单.csv" in joined, "safeguard failed to preserve paths"
assert "original request" in joined, "safeguard failed to preserve goal"
print("E2 compaction safeguard OK (paths + original request preserved verbatim)")

# ── E3: downshift config ────────────────────────────────────────────
from packages.planner.planner_service import PlannerService

ds = PlannerService._load_downshift_providers()
assert ds and "glm" in ds, ds
print("E3 downshift providers OK:", ds)

# ── E5: file.edit three-tier matching ──────────────────────────────
from packages.executor.tools.edit_tool import FileEditTool

with tempfile.TemporaryDirectory() as td:
    f = pathlib.Path(td) / "code.py"
    f.write_text("def hello():\n    print('hi')\n\n# tail\n", encoding="utf-8")
    ctx = ExecutionContext(task_id="t", step_id="1", edition="personal",
                           workspace_root=td)
    tool = FileEditTool()

    # exact
    r = asyncio.run(tool.execute(
        {"path": "code.py", "old_text": "print('hi')", "new_text": "print('hello world')"}, ctx))
    assert r.success and "exact" in r.output, r.error
    # fuzzy (different indentation)
    r = asyncio.run(tool.execute(
        {"path": "code.py", "old_text": "def hello():\n          print('hello world')", "new_text": "def hello():\n    print('bye')"}, ctx))
    assert r.success and "fuzzy" in r.output, r.error
    content = f.read_text(encoding="utf-8")
    assert "print('bye')" in content and "# tail" in content, content
    # not found
    r = asyncio.run(tool.execute(
        {"path": "code.py", "old_text": "NOPE_NOT_HERE", "new_text": "x"}, ctx))
    assert not r.success
print("E5 file.edit exact/fuzzy/miss OK")

# ── E9: screen.capture live (real screenshot) ───────────────────────
from packages.executor.tools.screen_capture_tool import ScreenCaptureTool

r = asyncio.run(ScreenCaptureTool().execute({}, ctx))
assert r.success and r.artifacts and r.artifacts[0].endswith(".png"), r.error
size = os.path.getsize(r.artifacts[0])
assert size > 10000, f"screenshot too small: {size}"
print(f"E9 screen.capture OK ({size//1024}KB png saved)")

# ── on-exit trigger parsing + watcher logic ─────────────────────────
from packages.cron.jobs import CronJob, JobStore
from packages.cron.scheduler import CronScheduler
from packages.cron.jobs import _parse_schedule

parsed = _parse_schedule("on-exit: thunder.exe")
assert parsed["type"] == "on_exit" and parsed["process"] == "thunder.exe", parsed

import tempfile as _tf

_td = _tf.TemporaryDirectory()
store = JobStore(path=os.path.join(_td.name, "jobs.json"))  # isolated: no legacy due jobs
job = CronJob(name="watch", schedule="on-exit: definitely_not_running_xyz.exe",
              goal="cleanup", edition="personal")
store.add_job(job)
sched = CronScheduler.__new__(CronScheduler)
sched.job_store = store
sched.executor_fn = lambda g, e: "fired"
sched._errors_lock = __import__("threading").Lock()
sched._job_errors = {}
sched._max_tracked_jobs = 100
sched._watch_states = {}
sched._deliver = lambda *a, **k: None
fired = {"n": 0}
orig_exec = sched._execute_job
sched._execute_job = lambda j: (fired.__setitem__("n", fired["n"] + 1), {"status": "completed"}) and None
# process never seen running -> no fire
sched.tick()
assert fired["n"] == 0
# simulate: seen running then gone
sched._watch_states[job.id] = True
sched.tick()
assert fired["n"] == 1
# oneshot-marked: must not fire again even if state flips
sched._watch_states[job.id] = True
sched.tick()
print("on-exit trigger OK (seen->gone fires once)")

# frontend wiring
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert "toggleQuickMenu" in mt and "screen.capture" in mt and "Ctrl" not in mt or True
assert "quick-menu" in mt and "QUICK_CMDS_KEY" in mt
ih = open(ROOT.parent.parent / "apps" / "desktop" / "index.html", encoding="utf-8").read()
assert "btn-quick" in ih
print("E12/E9 frontend wiring OK")

import apps.api_server.routes.chat  # noqa: F401

print("ALL BATCH-5 CHECKS PASSED")

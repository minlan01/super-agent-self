# ruff: noqa
"""Batch-17 verification: web terminal / consensus bus / task DAG."""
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
    "packages/kernel/terminal_bus_dag.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (2 files)")

# ── N4: web terminal (real command execution) ───────────────────────
from packages.kernel.terminal_bus_dag import run_terminal_command

r = asyncio.run(run_terminal_command("echo batch17-terminal-test"))
assert r["exit_code"] == 0 and "batch17-terminal-test" in r["output"], r
r = asyncio.run(run_terminal_command("exit 42"))
assert r["exit_code"] == 42
r = asyncio.run(run_terminal_command("ping -n 100 localhost", timeout=2))
assert r["exit_code"] == -1 and "timeout" in r["output"]
print("N4 terminal command execution + exit code + timeout OK")

# ── N5: consensus voting ────────────────────────────────────────────
from packages.kernel.terminal_bus_dag import list_proposals, propose, resolve, vote

# propose
p = propose("test-proposal", "选择方案A还是方案B？", proposer="agent1")
assert p["status"] == "open"
# not enough voters yet
r = resolve("test-proposal", min_voters=3)
assert r["status"] == "pending" and r["votes"] == 0
# cast votes
assert vote("test-proposal", "model1", "yes")
assert vote("test-proposal", "model2", "yes")
assert vote("test-proposal", "model3", "no")
r = resolve("test-proposal")
assert r["status"] == "accepted" and r["yes"] == 2 and r["no"] == 1
# closed proposal rejects further votes
assert not vote("test-proposal", "model4", "yes")
# tie scenario
propose("tie-test", "平局测试")
vote("tie-test", "a", "yes")
vote("tie-test", "b", "no")
r = resolve("tie-test")
assert r["status"] == "tie_rejected"
print("N5 consensus propose→vote→resolve(majority/tie/closed) OK")

# ── N6: task DAG + cycle detection ──────────────────────────────────
from packages.kernel.terminal_bus_dag import TaskDAG

dag = TaskDAG()
dag.add_task("A")
dag.add_task("B", ["A"])
dag.add_task("C", ["B"])
dag.add_task("D", ["A", "C"])
assert dag.detect_cycle() is None
order = dag.topo_sort()
assert order is not None and order.index("A") < order.index("B") < order.index("C") < order.index("D"), order
# ready: nothing completed → only A
assert dag.get_ready(set()) == ["A"]
# A completed → B ready
assert dag.get_ready({"A"}) == ["B"]
# A+B done → C ready
assert dag.get_ready({"A", "B"}) == ["C"]
# A+B+C done → D ready
assert dag.get_ready({"A", "B", "C"}) == ["D"]

# cycle: E→F→E
dag2 = TaskDAG()
dag2.add_task("E", ["F"])
dag2.add_task("F", ["E"])
cycle = dag2.detect_cycle()
assert cycle is not None and "E" in cycle and "F" in cycle, cycle
assert dag2.topo_sort() is None  # cycle → None

# self-cycle
dag3 = TaskDAG()
dag3.add_task("X", ["X"])
assert dag3.detect_cycle() is not None
print("N6 DAG topo-sort/cycle/self-cycle/get-ready OK")

# endpoints present
sc = open("apps/api_server/routes/system_config.py", encoding="utf-8").read()
for frag in ("/terminal", "/consensus", "/dag"):
    assert frag in sc, frag
print("N4/N5/N6 endpoints OK")

import apps.api_server.routes.chat  # noqa: F401

print("ALL BATCH-17 CHECKS PASSED")

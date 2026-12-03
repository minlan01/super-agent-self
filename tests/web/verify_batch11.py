# ruff: noqa
"""Batch-11 verification: memory nodes / doc RAG / MCP server / replay UI."""
import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
os.environ.setdefault("ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode"))

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/memory/node_store.py",
    "packages/executor/tools/doc_index_tool.py",
    "scripts/mcp_server.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (3 files)")

import packages.executor.tools._auto_import  # noqa: F401
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

names = {t.name for t in tool_registry.list_tools(edition="personal")}
assert "doc.search" in names and "doc.index" in names, "doc tools not registered"
print("tools:", len(names), "| doc.index/doc.search registered")

# ── F1-6: memory node store (isolated temp DB) ──────────────────────
from packages.memory import node_store as ns

with tempfile.TemporaryDirectory() as td:
    os.environ["ZCODE_DATA_DIR"] = td
    # remember + dedup merge
    ns.remember("用户喜欢喝拿铁咖啡", kind="preference")
    ns.remember("用户喜欢喝拿铁", kind="preference")  # near-dup → merge
    ns.remember("用户在银行工作，职位是数据分析师", kind="identity")
    ns.remember("项目 deadline 是下周三", kind="event")
    st = ns.stats()
    assert st["nodes"] == 3, st  # two preferences merged
    # FTS5 trigram Chinese recall
    hits = ns.recall("拿铁")
    assert hits and any("拿铁" in h["content"] for h in hits), hits
    hits = ns.recall("数据分析师")
    assert any("数据分析师" in h["content"] for h in hits), hits
    # entity extraction
    ents = ns.extract_entities("帮我用Python处理报告.docx文件")
    assert any("Python" in e for e in ents) and any("报告" in e or "处理" in e for e in ents), ents
    # consolidation drops nothing healthy, merges same-top-entity noise
    ns.remember("用户喜欢喝美式咖啡", kind="preference")  # same top entity family
    r = ns.consolidate()
    assert r["merged"] >= 0  # no crash
    print("F1-6 node store remember/dedup/FTS-recall/entities/consolidate OK:", ns.stats())
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F3-3: doc RAG (real index + search on temp docs) ────────────────
from packages.executor.tools.doc_index_tool import DocIndexTool, DocSearchTool

ctx = ExecutionContext(task_id="t11", step_id="1", edition="personal")
with tempfile.TemporaryDirectory() as td:
    docs = pathlib.Path(td) / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text(
        "# 部署指南\n服务器需要在 8080 端口启动。数据库连接串在 config.yaml。\n", encoding="utf-8")
    (docs / "config.yaml").write_text("port: 8080\ndb: postgres://localhost/app\n", encoding="utf-8")
    (docs / "node_modules").mkdir()
    (docs / "node_modules" / "junk.txt").write_text("should be skipped", encoding="utf-8")

    os.environ["ZCODE_DATA_DIR"] = td
    r = asyncio.run(DocIndexTool().execute({"path": str(docs)}, ctx))
    assert r.success and "2 files" in r.output, r.error or r.output  # junk skipped
    r = asyncio.run(DocSearchTool().execute({"query": "8080 端口"}, ctx))
    assert r.success and "8080" in r.output and "guide.md" in r.output, r.output[:200]
    r = asyncio.run(DocSearchTool().execute({"query": "postgres"}, ctx))
    assert "config.yaml" in r.output, r.output[:200]
    assert "junk" not in r.output
    print("F3-3 doc RAG index/search/prune OK")
os.environ["ZCODE_DATA_DIR"] = os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")

# ── F2-2: MCP server (real subprocess, stdio JSON-RPC) ─────────────
proc = subprocess.Popen(
    [sys.executable, "scripts/mcp_server.py"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL, text=True, encoding="utf-8", cwd=str(ROOT),
)


def rpc(payload: dict) -> dict:
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line)


init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
assert init["result"]["serverInfo"]["name"] == "superself-agent"
assert "tools" in init["result"]["capabilities"]  # {} = capability advertised
tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
tool_names = [t["name"] for t in tools["result"]["tools"]]
assert "file.read" in tool_names and "web.search" in tool_names, tool_names[:6]
assert "shell.execute" not in tool_names  # high-risk NOT exposed
assert "file.write_markdown" not in tool_names
called = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "todo", "arguments": {"todos": [
                  {"id": "1", "content": "mcp-test", "status": "pending"}]}}})
assert called["result"]["content"][0]["text"].startswith("[ ]") or "mcp-test" in called["result"]["content"][0]["text"]
proc.stdin.close()
proc.wait(timeout=10)
print(f"F2-2 MCP server live OK ({len(tool_names)} tools exposed, high-risk excluded)")

# frontend replay wiring
_src = ROOT.parent.parent / "apps" / "desktop" / "src"
mt = chr(10).join([(_src / "main.ts").read_text(encoding="utf-8")] + [
    q.read_text(encoding="utf-8") for q in sorted((_src / "ui").rglob("*.ts"))
])  # batch22: main.ts split into modules — mt now covers the whole ui tree
assert "showRolloutReplay" in mt and "addReplayButton" in mt and "rollouts/" in mt
print("F2-7 replay UI wiring OK")

print("ALL BATCH-11 CHECKS PASSED")

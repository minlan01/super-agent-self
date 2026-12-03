# ruff: noqa
"""Offline verification for phase: error classifier / session search / recovery injection / budget."""
import asyncio
import os
import pathlib

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
# Same DB as the running web server (start_web.py layout), so session_search
# verifies against real conversation data.
os.environ.setdefault(
    "ZCODE_DATA_DIR", os.path.join(os.environ.get("LOCALAPPDATA", ""), "zcode")
)
os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(os.environ["ZCODE_DATA_DIR"], "agent_platform.db"),
)

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/llm_gateway/error_classifier.py",
    "packages/planner/planner_service.py",
    "packages/db/repositories/conversation_repo.py",
    "packages/executor/tools/session_search_tool.py",
    "packages/agent_core/context_compressor.py",
    "packages/executor/executor_service.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (6 files)")

# ── A: classifier ──────────────────────────────────────────────────
from packages.llm_gateway.error_classifier import ErrorCategory, classify_error

c = classify_error(
    "DeepSeek API error: HTTP 400 - This model's maximum context length is 4097 tokens. "
    "However, you requested 5000 tokens. Please reduce the length of the messages."
)
assert c.category == ErrorCategory.CONTEXT_OVERFLOW, c
assert c.should_compress and c.should_retry
assert not classify_error("HTTP 429 Too Many Requests").should_compress
assert classify_error("HTTP 429 Too Many Requests").category == ErrorCategory.RATE_LIMITED
assert classify_error("Request timed out after 30s").category == ErrorCategory.TIMEOUT
assert classify_error("HTTP 413 Payload Too Large").category == ErrorCategory.CONTEXT_OVERFLOW
print("classifier: CONTEXT_OVERFLOW + regression OK")

# ── B: session_search tool ─────────────────────────────────────────
from packages.executor.tools.session_search_tool import SessionSearchTool
from packages.executor.tools.base import ExecutionContext
from packages.policy.unified_registry import tool_registry

assert tool_registry.get_tool("session_search") is not None, "session_search not registered"
ctx = ExecutionContext(task_id="t-verify", step_id="s1", edition="personal")
r = asyncio.run(SessionSearchTool().execute({"query": "介绍"}, ctx))
assert r.success, r.error
print("session_search registered + executes OK; sample:", (r.output or "")[:100].replace("\n", " "))

# ── C: recovery injection ──────────────────────────────────────────
from packages.agent_core.context_compressor import ContextCompressor
from packages.llm_gateway.base import LLMMessage

cc = ContextCompressor.__new__(ContextCompressor)  # no provider needed for the block
middle = [LLMMessage(role="user", content="帮我写一份季度报告"), LLMMessage(role="assistant", content="好的")]
tail = [LLMMessage(role="user", content="记得用中文写"), LLMMessage(role="assistant", content="明白")]
block = cc._build_recovery_block(middle, tail)
assert block and "季度报告" in block and "记得用中文写" in block, block
assert "session_search" in block
print("recovery block OK:", block.splitlines()[0])

# full compress() path with stubbed summary
class _StubCompressor(ContextCompressor):
    def __init__(self):
        super().__init__(provider_router=None) if False else None

    async def _generate_summary(self, msgs):
        return "stub summary"

msgs = [LLMMessage(role="system", content="sys")] + [
    LLMMessage(role="user" if i % 2 == 0 else "assistant", content=f"m{i} " + "x" * 50)
    for i in range(30)
]
stub = _StubCompressor()
out = asyncio.run(stub.compress(msgs, 100000))
joined = "\n".join(m.content for m in out)
assert "[Compressed Context Summary]" in joined
assert "[Context recovery" in joined
print(f"compress() injects recovery: {len(msgs)} → {len(out)} msgs OK")

# ── D: budget ──────────────────────────────────────────────────────
import packages.executor.executor_service as es

assert es.MAX_TOTAL_STEPS == 30 and es.MAX_REPLANS == 2
src = open("packages/executor/executor_service.py", encoding="utf-8").read()
assert "steps_executed >= MAX_TOTAL_STEPS" in src and "steps_executed += len(recovery_plan.steps)" in src
print("iteration budget wired OK")

print("ALL PHASE CHECKS PASSED")

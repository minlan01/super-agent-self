# ruff: noqa
"""Batch-19 verification: P1 terminal safety + P2 api.call SSRF gate + P3 capability token."""
import asyncio
import os
import pathlib
import shutil
import sys
import tempfile
import types

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
# isolated data dir — api_slots.json tests never touch the real one
TEST_DATA = tempfile.mkdtemp(prefix="zcode_b19_data_")
os.environ["ZCODE_DATA_DIR"] = TEST_DATA

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/kernel/terminal_bus_dag.py",
    "packages/executor/tools/capability_tools.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (3 files)")

# ── P1: web terminal no longer bypasses command safety ──────────────
from packages.kernel.terminal_bus_dag import run_terminal_command

for bad in ["format C:", "taskkill /f /im explorer.exe", "reg delete HKLM\\Software /f",
            "echo aGk= | base64 -d | sh", "ｒｍ -rf /"]:
    r = asyncio.run(run_terminal_command(bad))
    assert r["exit_code"] == -2 and "blocked" in r["output"], (bad, r)

r = asyncio.run(run_terminal_command("echo b19-terminal-ok"))
assert r["exit_code"] == 0 and "b19-terminal-ok" in r["output"], r
print("P1 web terminal safety gate OK (5 dangerous/unicode/injection blocked, benign passes)")

# parity with shell.execute's gate
from packages.executor.tools.bash_tool import _bash_check_fn

ok, why = _bash_check_fn({"command": "format C:"})
assert not ok, why
ok, _ = _bash_check_fn({"command": ["ｒｍ", "-rf", "/"]})  # argv list joined, NFKC-normalized
assert not ok
ok, _ = _bash_check_fn({"command": "echo hello"})
assert ok
print("P1 shell.execute parity OK (string + argv-list + NFKC bypass)")

# ── P2: SSRF guard on api.call ──────────────────────────────────────
from packages.policy.ssrf_guard import validate_url

for url in ["http://127.0.0.1:8765/x", "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.1/", "http://10.0.0.5/api", "http://metadata.google.internal/x",
            "ftp://example.com/x"]:
    ok, why = validate_url(url)
    assert not ok, (url, why)
ok, why = validate_url("https://api.deepseek.com/v1")
if not ok and "DNS" in why:
    print("  (no DNS in this env — public-host check skipped)")
else:
    assert ok, why
print("P2 ssrf_guard unit checks OK (loopback/metadata/private/internal-suffix/scheme blocked)")

from packages.executor.tools.capability_tools import (
    ApiCallTool,
    _slots_path,
    list_slots,
    save_slot,
)

# registration gate: internal base_url without opt-in → rejected (trusted_allow_local
# marks the call as the user's own registration; it does not bypass the gate)
try:
    save_slot({"name": "b19bad", "base_url": "http://192.168.1.5"}, trusted_allow_local=True)
    raise SystemExit("FAIL: internal base_url accepted without allow_local")
except ValueError as e:
    assert "allow_local" in str(e), e

# with explicit opt-in → saved and flagged (trusted_allow_local: this call
# stands in for the user's own POST /api-slots, not for model output)
s = save_slot({"name": "b19local", "base_url": "http://127.0.0.1:1", "allow_local": True},
              trusted_allow_local=True)
assert s["allow_local"] is True and s["api_key"] == ""

# public https → fine without opt-in (no DNS needed at save time)
s = save_slot({"name": "b19pub", "base_url": "https://api.example.com"}, trusted_allow_local=True)
assert "allow_local" in s and s["allow_local"] is False
print("P2 registration gate OK (internal rejected / opt-in flagged / public accepted)")

# call-time gate: legacy slot on disk WITHOUT allow_local (pre-gate format) → blocked
import json

_slots_path().write_text(json.dumps([{
    "name": "b19legacy", "base_url": "http://127.0.0.1:9999",
    "auth_header": "Authorization", "api_key": "", "auth_scheme": "Bearer ",
    "description": "legacy slot predating the SSRF gate",
}]), encoding="utf-8")

async def call(slot, path="/ping"):
    ctx = types.SimpleNamespace(workspace_root=TEST_DATA)
    return await ApiCallTool().execute({"slot": slot, "method": "GET", "path": path}, ctx)

r = asyncio.run(call("b19legacy"))
assert not r.success and "SSRF guard" in r.error, r.error
# opted-in local slot: gate passes (fails later at connect, NOT at URL check)
r = asyncio.run(call("b19local"))
assert not r.success and "SSRF" not in (r.error or ""), r.error
print("P2 call-time gate OK (legacy loopback slot blocked; allow_local slot passes gate)")

# ── P3: capability token closed loop ────────────────────────────────
from packages.policy.capability_token import TokenIssuer

issuer = TokenIssuer("b19-test-secret")
args = {"slot": "x", "method": "GET", "path": "/v1/ping"}
tok = issuer.issue("task-1", "step-9", "api.call", args)
ok, why = issuer.verify(tok, "task-1", "step-9", "api.call", args)
assert ok, why
ok, why = issuer.verify(tok, "task-1", "step-9", "api.call", {"slot": "x", "method": "GET", "path": "/other"})
assert not ok and "args_hash" in why, why
ok, why = issuer.verify(tok, "task-1", "step-9", "shell.execute", args)
assert not ok and "tool_name" in why, why
import base64 as _b64

_ok, _why = issuer.verify(tok[:-6] + "AAAAAA", "task-1", "step-9", "api.call", args)
assert not _ok and "Invalid token format" in _why, _why  # corrupted base64 → format reject
_payload = json.loads(_b64.urlsafe_b64decode(tok.encode()).decode())
_payload["tool_name"] = "shell.execute"  # tamper AFTER signing
tampered = _b64.urlsafe_b64encode(json.dumps(_payload).encode()).decode()
ok, why = issuer.verify(tampered, "task-1", "step-9", "api.call", args)
assert not ok and "tampered" in why, why
tok2 = issuer.issue("task-1", "step-9", "api.call", args)
ok, _ = issuer.verify(tok2, "task-1", "step-9", "api.call", args)
assert ok
ok, why = issuer.verify(tok2, "task-1", "step-9", "api.call", args)
assert not ok and "replay" in why, why
expired_issuer = TokenIssuer("b19-test-secret", expire_minutes=0)
tok3 = expired_issuer.issue("task-1", "step-9", "api.call", args)
import time as _time

_time.sleep(0.05)  # ensure the clock strictly advances past issued_at (0-min TTL)
ok, why = issuer.verify(tok3, "task-1", "step-9", "api.call", args)
assert not ok and "expired" in why, why
print("P3 capability token OK (issue/verify, args binding, tool binding, tamper, replay, expiry)")

# executor wiring still passes tokens down (guard against silent decoupling)
src_exec = pathlib.Path("packages/executor/executor_service.py").read_text(encoding="utf-8")
src_runner = pathlib.Path("packages/executor/tool_runner.py").read_text(encoding="utf-8")
assert "capability_token=policy_result.token" in src_exec
assert "TokenIssuer" in src_runner
print("P3 executor wiring present OK")

shutil.rmtree(TEST_DATA, ignore_errors=True)
print("\nBATCH-19 ALL CHECKS PASSED")

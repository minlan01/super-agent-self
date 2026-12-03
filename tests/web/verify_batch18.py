# ruff: noqa
"""Batch-18 verification: R1 junction detection + P1 single traversal + temp-dir semantics."""
import asyncio
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
# Isolated data dir so whitelist save/check never touch the real settings.json
TEST_DATA = tempfile.mkdtemp(prefix="zcode_b18_data_")
os.environ["ZCODE_DATA_DIR"] = TEST_DATA

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/executor/tools/doc_index_tool.py",
    "packages/security/sandbox_whitelist.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (2 files)")

from packages.executor.tools.doc_index_tool import (  # noqa: E402
    DocIndexTool,
    _connect,
    index_directory,
    search_docs,
)
from packages.security.sandbox_whitelist import SandboxWhitelist  # noqa: E402

BASE = pathlib.Path(tempfile.mkdtemp(prefix="zcode_b18_"))


def mklink_junction(link: pathlib.Path, target: pathlib.Path) -> None:
    r = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, f"mklink /J failed: {r.stdout} {r.stderr}"


def db_count(like_token: str, column: str = "chunk") -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM docs WHERE " + column + " LIKE ?",
            ("%" + like_token + "%",),
        ).fetchone()
    return row[0]


# ── 1. SandboxWhitelist temp semantics ──────────────────────────────
sw = SandboxWhitelist(TEST_DATA)
probe = BASE / "probe.txt"
probe.write_text("x", encoding="utf-8")

ok, reason = sw.check(str(probe))
assert ok, reason  # default (write ops): blanket temp allowance keeps working
ok, reason = sw.check(str(probe), allow_temp=False)
assert not ok and "白名单" in reason, (ok, reason)  # bulk-read: temp rejected
saved = sw.save([str(BASE)])
assert saved["saved"], saved  # temp subdir CAN be explicitly whitelisted
ok, reason = sw.check(str(probe), allow_temp=False)
assert ok, reason
print("temp semantics OK (write-allow / bulk-read-reject / whitelist-override)")

# ── 2. R1: junction escape blocked ──────────────────────────────────
ws = BASE / "ws"
(ws / "sub").mkdir(parents=True)
(ws / "sub" / "a.md").write_text("workspace doc alpha", encoding="utf-8")
vault = BASE / "outside" / "vault"
vault.mkdir(parents=True)
(vault / "secret.md").write_text("SECRETPAYLOAD-ZQ1 never-to-be-indexed", encoding="utf-8")
mklink_junction(ws / "sub" / "J", vault)
assert not (ws / "sub" / "J").is_symlink(), "junction unexpectedly visible to is_symlink()"

res = index_directory(str(ws), ws)
assert "error" in res and "junction" in res["error"], res
assert res.get("symlink_leaks") and "J" in res["symlink_leaks"][0], res
print("R1 junction escape blocked OK (junction invisible to is_symlink, caught via reparse attr)")

# ── 3. DB preserved when a re-index attempt aborts on violation ─────
clean = BASE / "clean"
(clean / "d").mkdir(parents=True)
(clean / "d" / "m.md").write_text("CLEANMARK-ZQ2 123", encoding="utf-8")
res = index_directory(str(clean))
assert res.get("files") == 1 and res.get("chunks") == 1, res
assert search_docs("CLEANMARK-ZQ2"), "fresh index searchable"
assert "error" in index_directory(str(ws), ws)  # failed attempt
assert search_docs("CLEANMARK-ZQ2"), "failed attempt wiped the previous index!"
print("DB preservation on violation OK")

# ── 4. internal junction: no error, content indexed exactly once ────
ws2 = BASE / "ws2"
(ws2 / "real").mkdir(parents=True)
(ws2 / "real" / "x.md").write_text("INNERLINK-ZQ3 xyz", encoding="utf-8")
mklink_junction(ws2 / "link2", ws2 / "real")
res = index_directory(str(ws2), ws2)
assert "error" not in res, res
n = db_count("INNERLINK-ZQ3")
via_link = db_count("link2", column="path")
assert n == 1, f"expected INNERLINK-ZQ3 once, got {n}"
assert via_link == 0, "content was indexed through the internal junction"
print("internal junction single-index OK (real path only, no dupes)")

# ── 5. regression: prune dirs + suffix filter + normal search ───────
ws3 = BASE / "ws3"
(ws3 / "node_modules" / "pkg").mkdir(parents=True)
(ws3 / "node_modules" / "pkg" / "dep.md").write_text("PRUNED-ZQ4 should be pruned", encoding="utf-8")
(ws3 / "top.md").write_text("VISIBLE-ZQ5 top-level doc", encoding="utf-8")
(ws3 / "blob.bin").write_text("binary-ish", encoding="utf-8")
res = index_directory(str(ws3))
assert res["files"] == 1, res
assert not search_docs("PRUNED-ZQ4")
assert search_docs("VISIBLE-ZQ5")
print("regression OK (prune + suffix filter + search)")

# ── 6. DocIndexTool end-to-end ──────────────────────────────────────
async def tool_case(path, workspace_root):
    ctx = types.SimpleNamespace(workspace_root=workspace_root)
    return await DocIndexTool().execute({"path": str(path)}, ctx)


r = asyncio.run(tool_case(ws, ws))  # workspace containing escape junction
assert not r.success and "junction" in r.error, r.error
r = asyncio.run(tool_case(ws2, ws2))  # workspace with internal junction only
assert r.success, r.error
tmp_root = pathlib.Path(tempfile.gettempdir()).resolve()
r = asyncio.run(tool_case(tmp_root, None))  # temp root, no workspace
assert not r.success and "白名单" in r.error, r.error
wld = BASE / "wld"
wld.mkdir(parents=True)
(wld / "w.md").write_text("WHITELIST-ZQ6 content", encoding="utf-8")
r = asyncio.run(tool_case(wld, None))  # explicitly whitelisted temp subdir
assert r.success, r.error
assert search_docs("WHITELIST-ZQ6")
print("DocIndexTool end-to-end OK (leak-reject / internal-ok / temp-reject / whitelist-allow)")

shutil.rmtree(BASE, ignore_errors=True)
shutil.rmtree(TEST_DATA, ignore_errors=True)
print("\nBATCH-18 ALL CHECKS PASSED")

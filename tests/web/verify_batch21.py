# ruff: noqa
"""Batch-21 verification: backup/restore wiring + health circuit + key pool + usage API."""
import asyncio
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile

os.environ.setdefault("ZCODE_API_PROFILE", "desktop")
os.environ.setdefault("DEEPSEEK_API_KEY", "sk-dummy")
TEST_DATA = tempfile.mkdtemp(prefix="zcode_b21_data_")
os.environ["ZCODE_DATA_DIR"] = TEST_DATA

ROOT = pathlib.Path(__file__).resolve().parent.parent / "services" / "control-core"
os.chdir(str(ROOT))

import ast

for f in [
    "packages/kernel/cost_tracker.py",
    "packages/llm_gateway/provider_router.py",
    "apps/api_server/routes/system_config.py",
]:
    ast.parse(open(f, encoding="utf-8").read())
print("syntax OK (3 files)")

# ── P7: backup service full cycle on an isolated DB ─────────────────
from packages.admin.backup_service import BackupError, BackupService, RestoreError

db_dir = pathlib.Path(TEST_DATA) / "dbcase"
db_dir.mkdir(parents=True)
db_path = db_dir / "agent_platform.db"
conn = sqlite3.connect(str(db_path))
conn.execute("CREATE TABLE t (v TEXT)")
conn.execute("INSERT INTO t VALUES ('before-backup')")
conn.commit()
conn.close()

backup_dir = db_dir / "backups"
db_url = "sqlite:///" + str(db_path)
created = BackupService.create_backup(db_url, str(backup_dir))
assert pathlib.Path(created).exists()
entries = BackupService.list_backups(str(backup_dir))
assert len(entries) == 1 and entries[0]["filename"] == pathlib.Path(created).name, entries

# mutate the DB, then restore → original row is back
conn = sqlite3.connect(str(db_path))
conn.execute("DELETE FROM t")
conn.commit()
conn.close()
assert BackupService.restore_backup(db_url, created, str(backup_dir))
conn = sqlite3.connect(str(db_path))
rows = conn.execute("SELECT v FROM t").fetchall()
conn.close()
assert rows == [("before-backup",)], rows

# invalid file rejected; traversal rejected; delete works
junk = backup_dir / "junk.db"
junk.write_text("not sqlite")
try:
    BackupService.restore_backup(db_url, str(junk), str(backup_dir))
    raise SystemExit("FAIL: junk accepted")
except RestoreError:
    pass
try:
    BackupService.restore_backup(db_url, str(db_dir / ".." / "agent_platform.db"), str(backup_dir))
    raise SystemExit("FAIL: traversal accepted")
except (RestoreError, BackupError):
    pass
assert BackupService.delete_backup(created, str(backup_dir))
assert BackupService.list_backups(str(backup_dir)) == [] or all(
    e["filename"] != pathlib.Path(created).name for e in BackupService.list_backups(str(backup_dir))
)
print("P7 backup service OK (create/list/restore/integrity/traversal/delete)")

# route wiring present
src = pathlib.Path("apps/api_server/routes/system_config.py").read_text(encoding="utf-8")
for needle in ('"/backup"', '"/backup/restore"', '"/usage"', "BackupService"):
    assert needle in src, needle
print("P7/P9 route wiring OK (/backup x4 + /usage)")

# ── P8: health circuit + credential pool (functional) ───────────────
from packages.llm_gateway.credential_pool import CredentialPool
from packages.llm_gateway.health_tracker import ProviderHealthTracker

ht = ProviderHealthTracker()
p = "b21prov"
assert ht.is_healthy(p)
for i in range(10):
    ht.record_failure(p, f"err {i}")
assert not ht.is_healthy(p)
ht.record_success(p)
assert ht.is_healthy(p)
ht.record_rate_limit(p, __import__("time").time() + 3600)
assert not ht.is_healthy(p)  # rate-limit cooldown overrides success-reset? no: success cleared it

pool = CredentialPool(["k1", "k2", "k3"])
async def rot(n):
    return [await pool.rotate() for _ in range(n)]
got = asyncio.run(rot(4))
assert got == ["k1", "k2", "k3", "k1"], got
asyncio.run(pool.mark_invalid("k2"))
got = asyncio.run(rot(2))
assert "k2" not in got and len(set(got)) == 2, got
asyncio.run(pool.add_key("k9"))
assert pool.size() == 3
empty = CredentialPool([])
assert asyncio.run(empty.rotate()) is None
print("P8 health tracker + credential pool OK (circuit, cooldown, round-robin, invalidation)")

# router consults them (guard against silent decoupling)
rsrc = pathlib.Path("packages/llm_gateway/provider_router.py").read_text(encoding="utf-8")
assert "health_tracker.is_healthy" in rsrc and "record_rate_limit" in rsrc
assert "credential_pools" in rsrc
print("P8 router wiring guard OK")

# ── P9: usage API shape (four segments + series + ranges) ───────────
from packages.kernel import cost_tracker as ct

ct.record_usage("deepseek", 1000, 500, cache_tokens=300)
ct.record_usage("deepseek", 200, 100)
ct.record_usage("glm", 50, 10)
u = ct.get_usage(days=7)
assert u["totals"]["calls"] == 3
assert u["totals"]["prompt_tokens"] == 1250
assert u["totals"]["cache_tokens"] == 300
assert u["providers"]["deepseek"]["calls"] == 2
assert u["providers"]["glm"]["calls"] == 1
assert len(u["daily"]) >= 1 and u["daily"][-1]["calls"] == 3
u1 = ct.get_usage(days=1)
assert u1["range_days"] == 1 and u1["totals"]["calls"] == 3
# cache column default-safe on old entries lacking the key
old = ct._load()
old["daily"]["2000-01-01"] = {"deepseek": {"calls": 1, "prompt_tokens": 10,
                                           "completion_tokens": 5, "cost_usd": 0.01}}
ct._save(old)
u30 = ct.get_usage(days=30)
assert u30["dates"][0] == "2000-01-01" and u30["daily"][0]["cache_tokens"] == 0
assert u30["totals"]["calls"] == 4
print("P9 usage API OK (4-segment totals, per-provider, daily series, range filter, legacy-safe)")

shutil.rmtree(TEST_DATA, ignore_errors=True)
print("\nBATCH-21 ALL CHECKS PASSED")

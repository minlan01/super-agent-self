"""Tests for the stalled_recovery time path (aware-UTC/naive tz bug).

SQLite stores aware-UTC datetimes as offset-less strings, so values read
back are naive and `.timestamp()` used to apply the machine's local
offset — on UTC+8 a freshly created task's elapsed came back ≈ +28800s
and was staged as stage 4 (rollback). `_elapsed_s` pins naive values to
UTC; these tests lock that behavior in.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import sessionmaker

from packages.kernel.stalled_recovery import (
    _elapsed_s,
    _get_stalled_tasks,
)


class TestElapsedS:
    def test_aware_utc_now_small_elapsed(self):
        assert 0 <= _elapsed_s(datetime.now(UTC)) < 2

    def test_naive_now_read_as_utc_not_local(self):
        # datetime.now(UTC).replace(tzinfo=None) reproduces exactly what
        # SQLite hands back for an aware-UTC column: naive. Reading it as
        # local time (pre-fix) yields ≈ +28800 on UTC+8 machines; reading
        # it as UTC must stay ≈ 0.
        naive = datetime.now(UTC).replace(tzinfo=None)
        assert 0 <= _elapsed_s(naive) < 2

    def test_non_datetime_returns_zero(self):
        assert _elapsed_s("not-a-time") == 0

    @pytest.mark.skipif(
        not hasattr(time, "tzset"), reason="time.tzset unavailable on Windows"
    )
    def test_negative_offset_tz_env(self, monkeypatch):
        # POSIX-only: with TZ=America/New_York (UTC-5), a naive-UTC value
        # 100s old misread as local time would give elapsed ≈ -17900;
        # UTC pinning must keep it ≈ 100.
        old = os.environ.get("TZ")
        monkeypatch.setenv("TZ", "America/New_York")
        time.tzset()
        try:
            naive = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=100)
            assert 95 <= _elapsed_s(naive) < 120
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_naive_old_task_never_negative_elapsed(self):
        # tzset-free stand-in for the negative-offset case: a naive value
        # 100s old must read ≈100 under UTC interpretation. Interpreted as
        # UTC-5 local time instead it would read ≈ -17900 — forbidden on
        # any machine tz.
        naive = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=100)
        assert -5 < _elapsed_s(naive) < 120

    def test_aware_non_utc_offset_handled(self):
        # Windows-safe aware-branch coverage (tzset is unavailable here):
        # an aware value in a non-UTC zone (UTC-5) carries its offset, so
        # .timestamp() is exact and elapsed must stay ≈0 on any machine tz.
        aware = datetime.now(UTC).astimezone(timezone(timedelta(hours=-5)))
        assert 0 <= _elapsed_s(aware) < 2


# ── DB path: a fresh task must never be staged ──────────────────────────────


@pytest.fixture
def patched_session(db_engine, monkeypatch):
    """Point packages.db.session.SessionLocal at the in-memory test engine."""
    from packages.db import session as db_session_module

    factory = sessionmaker(bind=db_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_session_module, "SessionLocal", factory)
    return factory


class TestGetStalledTasksTimePath:
    def test_fresh_utc_task_not_stalled(self, patched_session):
        # DB-level regression: an EXECUTING task whose created_at is
        # aware UTC reads back naive from SQLite. Pre-fix its elapsed was
        # ≈ +28800 on UTC+8 → listed at stage 4 (rollback); post-fix it
        # must stay out of the stalled list entirely.
        from packages.db.models import Task, TaskStatus

        session = patched_session()
        try:
            task = Task(goal="tz probe", status=TaskStatus.EXECUTING,
                        created_at=datetime.now(UTC))
            # positive control: a genuinely stalled task must still be
            # listed — proves the scan ran (a swallowed exception would
            # return [] and silently satisfy the `not any` below).
            old = Task(goal="tz control", status=TaskStatus.EXECUTING,
                       created_at=datetime.now(UTC) - timedelta(seconds=1000))
            session.add_all([task, old])
            session.commit()
            task_id = task.id
            old_id = old.id
        finally:
            session.close()

        stalled = _get_stalled_tasks()
        assert not any(e["task_id"] == task_id for e in stalled)
        entry = next(e for e in stalled if e["task_id"] == old_id)
        assert entry["stage"] == 4
        assert 900 <= entry["elapsed_s"] <= 1100

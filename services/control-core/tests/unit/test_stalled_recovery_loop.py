"""Tests for A2 tool-loop detection (BaiLongma 8-window/2-unique rule)
in stalled_recovery, its wiring into _get_stalled_tasks, and the
heartbeat rendering of loop findings.

Time-path notes: the module's elapsed staging has a known tz bug
(aware-UTC timestamps round-trip through SQLite as naive strings, so
`.timestamp()` applies the machine's local offset). No test here
asserts on that path's numbers — the loop/stall merge is covered as
the pure `_merge_loop_entries` with literal dicts, and the DB tests
seed fresh rows only, so nothing depends on how the bug resolves.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from packages.db.models import StepStatus, TaskStatus
from packages.kernel import stalled_recovery
from packages.kernel.stalled_recovery import (
    LOOP_MAX_UNIQUE,
    LOOP_WINDOW,
    _get_looping_tasks,
    _get_stalled_tasks,
    _merge_loop_entries,
    canonical_args,
    detect_tool_loop,
)

# ── detect_tool_loop: pure rule ─────────────────────────────────────────────


def _pair(name: str, args: str = "{}") -> tuple[str, str]:
    return (name, args)


class TestDetectToolLoop:
    def test_eight_identical_calls_loop(self):
        calls = [_pair("read_file", '{"path":"a.txt"}')] * LOOP_WINDOW
        assert detect_tool_loop(calls) is True

    def test_two_alternating_actions_loop(self):
        a, b = _pair("read_file", '{"path":"a.txt"}'), _pair("write_file", '{"path":"b.txt"}')
        calls = [a, b] * (LOOP_WINDOW // 2)
        assert detect_tool_loop(calls) is True

    def test_three_distinct_actions_no_loop(self):
        calls = [_pair("a"), _pair("a"), _pair("a"),
                 _pair("a"), _pair("a"), _pair("a"),
                 _pair("b"), _pair("c")]
        assert detect_tool_loop(calls) is False

    def test_below_full_window_never_loops(self):
        # even all-identical calls stay silent until the window is full
        assert detect_tool_loop([_pair("t")] * (LOOP_WINDOW - 1)) is False
        assert detect_tool_loop([_pair("t")]) is False
        assert detect_tool_loop([]) is False

    def test_seven_unique_in_eight_no_loop(self):
        # [A,B,C,D,E,F,G,A]: window full but 7 distinct actions → healthy
        calls = [_pair(f"tool_{i}") for i in range(7)] + [_pair("tool_0")]
        assert len(calls) == LOOP_WINDOW and len(set(calls)) == 7
        assert detect_tool_loop(calls) is False

    def test_only_last_window_examined(self):
        # [A*7, B, C]: the first-8 slice holds 2 unique (would loop under
        # a whole-list reading), but only the most recent 8 are examined
        # → 3 unique there → no loop
        calls = [_pair("a")] * 7 + [_pair("b"), _pair("c")]
        assert len(calls) == LOOP_WINDOW + 1
        assert detect_tool_loop(calls) is False
        # one more A slides B out: the window becomes all-A → loop
        assert detect_tool_loop(calls[:7] + [_pair("a"), _pair("c")]) is True

    def test_args_key_order_irrelevant(self):
        # canonical_args fingerprints equal content identically regardless
        # of dict key order — alternating spellings count as ONE action
        a = canonical_args({"path": "a.txt", "encoding": "utf-8"})
        b = canonical_args({"encoding": "utf-8", "path": "a.txt"})
        assert a == b
        calls = [("read_file", a if i % 2 == 0 else b) for i in range(LOOP_WINDOW)]
        assert detect_tool_loop(calls) is True

    def test_custom_window_and_max_unique(self):
        a, b = _pair("t1"), _pair("t2")
        assert detect_tool_loop([a, b, a, b], window=4, max_unique=1) is False
        assert detect_tool_loop([a, b, a, b], window=4, max_unique=2) is True
        assert detect_tool_loop([a, b, a], window=4, max_unique=2) is False
        assert LOOP_WINDOW == 8 and LOOP_MAX_UNIQUE == 2


class TestCanonicalArgs:
    def test_key_order_irrelevant(self):
        assert canonical_args({"path": "a", "encoding": "utf-8"}) == \
            canonical_args({"encoding": "utf-8", "path": "a"})

    def test_circular_args_fall_back_to_repr(self):
        # json.dumps raises ValueError on circular refs; repr must win
        d: dict = {}
        d["self"] = d
        out = canonical_args(d)
        assert "self" in out and "{" in out


# ── wiring: _get_looping_tasks / _get_stalled_tasks ──────────────────────────


def _seed_task(session, goal, steps, *, task_status=TaskStatus.EXECUTING,
               step_status=StepStatus.COMPLETED, created_at=None, step_updated_at=None):
    """Insert one task with the given steps and return its id.

    Each step is (tool_name, args) using `step_status`, or
    (tool_name, args, status) for a per-step override.
    """
    from packages.db.models import Task, TaskStep

    task = Task(goal=goal, status=task_status)
    if created_at is not None:
        task.created_at = created_at
    session.add(task)
    session.flush()
    for order, spec in enumerate(steps):
        tool_name, args = spec[0], spec[1]
        status = spec[2] if len(spec) > 2 else step_status
        step = TaskStep(task_id=task.id, step_order=order, tool_name=tool_name,
                        args=args, status=status)
        if step_updated_at is not None:
            step.updated_at = step_updated_at
        session.add(step)
    session.commit()
    return task.id


def _all_tasks(session):
    from packages.db.models import Task

    return session.execute(select(Task)).scalars().all()


@pytest.fixture
def patched_session(db_engine, monkeypatch):
    """Point packages.db.session.SessionLocal at the in-memory test engine."""
    from packages.db import session as db_session_module

    factory = sessionmaker(bind=db_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_session_module, "SessionLocal", factory)
    return factory


class TestGetLoopingTasks:
    def test_looping_task_flagged_with_loop_marker(self, patched_session):
        session = patched_session()
        try:
            task_id = _seed_task(
                session, "loop probe",
                [("read_file", {"path": "a.txt"})] * LOOP_WINDOW,
            )
            tasks = _all_tasks(session)
        finally:
            session.close()

        looping = _get_looping_tasks(session, tasks)
        assert [t["task_id"] for t in looping] == [task_id]
        entry = looping[0]
        assert entry["loop"] is True
        assert entry["stage"] == 1
        assert entry["unique_actions"] == 1
        assert entry["goal"] == "loop probe"

    def test_two_action_cycle_flags_with_two_unique(self, patched_session):
        steps = [("read_file", {"path": "a.txt"}), ("write_file", {"path": "b.txt"})]
        session = patched_session()
        try:
            _seed_task(session, "alternating probe", steps * (LOOP_WINDOW // 2))
            tasks = _all_tasks(session)
        finally:
            session.close()

        looping = _get_looping_tasks(session, tasks)
        assert len(looping) == 1
        assert looping[0]["unique_actions"] == 2

    def test_distinct_steps_not_flagged(self, patched_session):
        session = patched_session()
        try:
            _seed_task(
                session, "healthy probe",
                [("read_file", {"path": "a.txt"}),
                 ("web_search", {"q": "x"}),
                 ("write_file", {"path": "b.txt"})],
            )
            tasks = _all_tasks(session)
        finally:
            session.close()

        assert _get_looping_tasks(session, tasks) == []

    def test_only_latest_eight_steps_judged(self, patched_session):
        pair = ("read_file", {"path": "a.txt"})
        session = patched_session()
        try:
            # 9 finished steps: 7 identical + B + C — the first-8 slice
            # would hold 2 unique, but only the latest 8 are judged
            # (A*6, B, C = 3 unique) → no loop
            _seed_task(session, "slid out", [pair] * 7 + [("t_b", {}), ("t_c", {})])
            # 9 steps: A*8 + B — latest 8 hold 2 unique → loop
            slid_in = _seed_task(session, "slid in", [pair] * 8 + [("t_b", {})])
            tasks = _all_tasks(session)
        finally:
            session.close()

        looping = _get_looping_tasks(session, tasks)
        assert [t["task_id"] for t in looping] == [slid_in]

    def test_skipped_steps_not_counted(self, patched_session):
        # executor replans leave SKIPPED rows behind — 8 identical SKIPPED
        # steps must not masquerade as repeated tool calls
        pair = ("read_file", {"path": "a.txt"})
        session = patched_session()
        try:
            _seed_task(
                session, "skipped probe",
                [(pair[0], pair[1], StepStatus.SKIPPED)] * LOOP_WINDOW
                + [("write_file", {"path": "b.txt"}, StepStatus.COMPLETED)],
            )
            tasks = _all_tasks(session)
        finally:
            session.close()

        assert _get_looping_tasks(session, tasks) == []

    def test_pending_steps_not_counted(self, patched_session):
        # a plan skeleton (all steps still PENDING) is not a loop signal
        pair = ("read_file", {"path": "a.txt"})
        session = patched_session()
        try:
            _seed_task(session, "pending probe", [pair] * LOOP_WINDOW,
                       step_status=StepStatus.PENDING)
            tasks = _all_tasks(session)
        finally:
            session.close()

        assert _get_looping_tasks(session, tasks) == []

    def test_failed_steps_count(self, patched_session):
        # FAILED steps are finished work — they participate in the window
        pair = ("exec_command", {"cmd": "make test"})
        session = patched_session()
        try:
            _seed_task(
                session, "failed probe",
                [(pair[0], pair[1], StepStatus.FAILED)] * (LOOP_WINDOW - 1)
                + [("list_dir", {}, StepStatus.FAILED)],
            )
            tasks = _all_tasks(session)
        finally:
            session.close()

        looping = _get_looping_tasks(session, tasks)
        assert len(looping) == 1
        assert looping[0]["unique_actions"] == 2

    def test_non_executing_task_not_counted(self, patched_session):
        pair = ("read_file", {"path": "a.txt"})
        session = patched_session()
        try:
            done_id = _seed_task(session, "finished loop", [pair] * LOOP_WINDOW,
                                 task_status=TaskStatus.COMPLETED)
            _seed_task(session, "active loop", [pair] * LOOP_WINDOW)
            tasks = _all_tasks(session)
        finally:
            session.close()

        looping = _get_looping_tasks(session, tasks)
        assert len(looping) == 1
        assert looping[0]["task_id"] != done_id


class TestGetStalledTasksWiring:
    @staticmethod
    def _stub_loop_entry(task_id):
        return {
            "task_id": task_id, "status": "executing", "goal": "stub",
            "elapsed_s": 0, "stage": 1, "loop": True, "unique_actions": 2,
        }

    def test_loop_entry_merges_into_single_entry(self, patched_session, monkeypatch):
        session = patched_session()
        try:
            task_id = _seed_task(
                session, "merge probe",
                [("read_file", {"path": "a.txt"})] * LOOP_WINDOW,
            )
        finally:
            session.close()

        received: list[list[str]] = []

        def fake_looping(db, tasks):
            received.append([t.id for t in tasks])
            return [self._stub_loop_entry(task_id)]

        monkeypatch.setattr(stalled_recovery, "_get_looping_tasks", fake_looping)
        entries = [t for t in _get_stalled_tasks() if t["task_id"] == task_id]
        # one entry only — the loop scan never duplicates the task
        assert len(entries) == 1
        assert entries[0]["loop"] is True
        assert entries[0]["unique_actions"] == 2
        # the merge reuses the caller's session + task list (single query)
        assert received == [[task_id]]

    def test_non_looping_task_not_loop_flagged(self, patched_session, monkeypatch):
        session = patched_session()
        try:
            task_id = _seed_task(
                session, "healthy probe",
                [("read_file", {"path": "a.txt"}),
                 ("web_search", {"q": "x"}),
                 ("write_file", {"path": "b.txt"})],
            )
        finally:
            session.close()

        monkeypatch.setattr(stalled_recovery, "_get_looping_tasks", lambda db, tasks: [])
        stalled = _get_stalled_tasks()
        assert not any(t["task_id"] == task_id and t.get("loop") for t in stalled)

    def test_real_looping_task_enters_stalled_list(self, patched_session):
        # end-to-end, no stub: the single-session wiring produces one
        # loop-flagged entry for a fresh looping task
        session = patched_session()
        try:
            task_id = _seed_task(
                session, "e2e loop probe",
                [("read_file", {"path": "a.txt"})] * LOOP_WINDOW,
            )
        finally:
            session.close()

        entries = [t for t in _get_stalled_tasks() if t["task_id"] == task_id]
        assert len(entries) == 1
        assert entries[0]["loop"] is True
        assert entries[0]["stage"] >= 1
        assert entries[0]["unique_actions"] == 1


# ── merge: _merge_loop_entries (pure — literal dicts, no DB/clock) ───────────


class TestMergeLoopEntries:
    @staticmethod
    def _loop(task_id, unique_actions=2):
        return {
            "task_id": task_id, "status": "executing", "goal": "loop",
            "elapsed_s": 5, "stage": 1, "loop": True,
            "unique_actions": unique_actions,
        }

    def test_existing_entry_flagged_not_duplicated(self):
        # the elapsed-derived stage (4) must survive the merge — the loop
        # finding only flags the entry, it never re-stages it
        stalled = [{
            "task_id": "t1", "status": "executing", "goal": "stalled",
            "elapsed_s": 900, "stage": 4,
        }]
        merged = _merge_loop_entries(stalled, [self._loop("t1")])

        assert len(merged) == 1
        assert merged[0]["loop"] is True
        assert merged[0]["unique_actions"] == 2
        assert merged[0]["stage"] == 4
        assert merged[0]["elapsed_s"] == 900

    def test_unknown_loop_task_appended(self):
        stalled = [{
            "task_id": "t1", "status": "executing", "goal": "stalled",
            "elapsed_s": 900, "stage": 4,
        }]
        merged = _merge_loop_entries(stalled, [self._loop("t2")])

        assert [t["task_id"] for t in merged] == ["t1", "t2"]
        assert merged[1]["loop"] is True
        assert merged[1]["stage"] == 1
        assert merged[1]["unique_actions"] == 2

    def test_empty_loops_return_stalled_as_is(self):
        stalled = [{"task_id": "t1", "status": "executing", "goal": "g",
                    "elapsed_s": 400, "stage": 2}]
        assert _merge_loop_entries(stalled, []) == stalled


# ── heartbeat rendering ──────────────────────────────────────────────────────


class TestHeartbeatLoopFindings:
    @staticmethod
    def _regular(idx):
        return {
            "task_id": f"reg{idx}".ljust(36, "0"), "status": "executing",
            "goal": "g", "elapsed_s": 400, "stage": 2,
        }

    @staticmethod
    def _loop(unique_actions):
        return {
            "task_id": "loop".ljust(36, "0"), "status": "executing",
            "goal": "g", "elapsed_s": 5, "stage": 1,
            "loop": True, "unique_actions": unique_actions,
        }

    def _findings(self, monkeypatch, stalled):
        from packages.kernel.heartbeat import HeartbeatService

        monkeypatch.setattr(stalled_recovery, "_get_stalled_tasks", lambda: stalled)
        monkeypatch.setattr("packages.kernel.rollout.find_interrupted", lambda: [])
        return HeartbeatService()._findings()

    def test_loop_item_not_starved_and_has_own_text(self, monkeypatch):
        # loop entry comes LAST: a plain [:3] cut would drop it
        stalled = [self._regular(1), self._regular(2), self._regular(3), self._loop(2)]
        findings = self._findings(monkeypatch, stalled)

        stalled_lines = [f for f in findings if f.startswith("任务 ")]
        assert len(stalled_lines) == 3  # 2 regular + 1 loop, cap preserved
        loop_lines = [f for f in stalled_lines if "疑似陷入循环" in f]
        assert len(loop_lines) == 1
        assert "最近 8 步仅 2 种动作" in loop_lines[0]
        # regular entries keep the elapsed copy
        assert any("400s 无进展" in f for f in stalled_lines)
        assert not any("疑似陷入循环" in f and "无进展" in f for f in stalled_lines)

    def test_loop_only_findings(self, monkeypatch):
        findings = self._findings(monkeypatch, [self._loop(1)])
        assert any("疑似陷入循环" in f and "仅 1 种动作" in f for f in findings)

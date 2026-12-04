"""A′9 heartbeat delivery contract — findings are private by default, the
LLM may stay silent, only findings never surfaced before reach it, and
three consecutive LLM outbounds without a user action mute further
outbound until ``note_user_activity()`` fires (the daily brief card
always flows).

Mirrors the ``isolated_heartbeat`` fixture of test_heartbeat_lifespan
(temp data dir + singleton reset) so neither the developer's real
heartbeat.json nor data/ stores are touched; the LLM, notifier and
brief-card are stubbed at the service seams, so ``llm_mode`` is set
directly on the state dict instead of ``configure()`` (which would
start the thread).
"""

import time

import pytest


@pytest.fixture()
def isolated_heartbeat(monkeypatch, tmp_path):
    """Fresh HeartbeatService bound to a temp heartbeat.json."""
    import packages.kernel.heartbeat as hb

    monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(hb, "_service", None)
    yield hb
    if hb._service is not None:
        hb._service.stop()  # safety net if a test fails before cleanup


def _task(n: int) -> str:
    return f"task-{n}".ljust(36, "0")


class _Stubbed:
    """HeartbeatService with every delivery seam stubbed; ``findings`` and
    ``brief`` are mutable between beats to simulate the world changing."""

    def __init__(self, hb, monkeypatch, llm_text="任务卡住了，请看一眼", llm_tick=0, brief=None):
        self.svc = hb.HeartbeatService()
        self.calls = {"notify": [], "card": [], "llm": []}
        self.findings: list[tuple[str, str]] = []
        self.brief = brief
        monkeypatch.setattr(self.svc, "_findings_with_ids", lambda: self.findings)
        monkeypatch.setattr(self.svc, "_daily_brief", lambda: self.brief)

        def _llm(lines):
            self.calls["llm"].append(lines)
            return llm_text, llm_tick

        monkeypatch.setattr(self.svc, "_llm_directed_brief", _llm)
        monkeypatch.setattr(self.svc, "_notify", lambda m: self.calls["notify"].append(m))
        monkeypatch.setattr(self.svc, "_emit_brief_card", lambda b: self.calls["card"].append(b))


def test_findings_stay_private_without_llm_mode(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.findings = [(_task(1), "任务 task-1… 停滞")]
    r = s.svc.beat(force=True)

    assert r["silent"] is True
    assert r["notified"] is False
    assert s.calls["notify"] == []
    assert s.calls["llm"] == []  # no LLM cost outside llm_mode
    assert r["muted"] is False


def test_llm_mode_new_findings_are_sent_once(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.svc._state["llm_mode"] = True
    s.findings = [(_task(1), "任务 task-1… 停滞")]
    r = s.svc.beat(force=True)

    assert r["silent"] is False
    assert r["notified"] is True
    assert s.calls["notify"] == ["任务卡住了，请看一眼"]
    assert s.calls["llm"] == [["任务 task-1… 停滞"]]
    assert s.svc._state["unanswered_streak"] == 1
    assert s.svc._state["last_findings_ids"] == [_task(1)]
    assert r["findings"] == ["任务 task-1… 停滞"]
    assert r["new_findings"] == 1


def test_same_findings_not_resurfaced_on_second_beat(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.svc._state["llm_mode"] = True
    s.findings = [(_task(1), "任务 task-1… 停滞")]
    s.svc.beat(force=True)

    r2 = s.svc.beat()  # same batch again — nothing new to say
    assert r2["silent"] is True
    assert r2["notified"] is False
    assert r2["new_findings"] == 0
    assert len(s.calls["llm"]) == 1  # LLM not consulted again
    assert len(s.calls["notify"]) == 1


def test_llm_empty_text_means_silence(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch, llm_text=None)
    s.svc._state["llm_mode"] = True
    s.findings = [(_task(1), "任务 task-1… 停滞")]
    r = s.svc.beat(force=True)

    assert s.calls["notify"] == []  # no deterministic fallback
    assert r["silent"] is True
    assert r["notified"] is False
    # surfaced ids still advance so the same finding is not retried forever
    assert s.svc._state["last_findings_ids"] == [_task(1)]


def test_three_unanswered_outbounds_mute_llm_but_not_brief(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.svc._state["llm_mode"] = True
    for n in (1, 2, 3):
        s.findings = [(_task(n), f"任务 task-{n}… 停滞")]
        assert s.svc.beat(force=True)["notified"] is True
    assert s.svc._state["unanswered_streak"] == 3

    # 4th beat: fresh findings + the daily brief, no force — the mute is a
    # hard rule but the brief card is exempt.
    s.findings = [(_task(4), "任务 task-4… 停滞")]
    s.brief = "☀️ 今日简报"
    r4 = s.svc.beat()

    assert r4["muted"] is True
    assert r4["notified"] is False
    assert r4["silent"] is False  # the brief went out
    assert len(s.calls["llm"]) == 3  # LLM not consulted while muted
    assert len(s.calls["notify"]) == 3
    assert s.calls["card"] == ["☀️ 今日简报"]


def test_user_activity_reopens_llm_outbound(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.svc._state["llm_mode"] = True
    s.findings = [(_task(1), "任务 task-1… 停滞")]
    s.svc.beat(force=True)
    assert s.svc._state["unanswered_streak"] == 1

    s.svc.note_user_activity()
    assert s.svc._state["unanswered_streak"] == 0
    assert s.svc._state["last_user_ts"] > 0

    s.findings = [(_task(2), "任务 task-2… 停滞")]
    r = s.svc.beat(force=True)
    assert r["notified"] is True
    assert len(s.calls["notify"]) == 2


def test_brief_flows_regardless_of_mute_and_gap(isolated_heartbeat, monkeypatch):
    s = _Stubbed(isolated_heartbeat, monkeypatch)
    s.svc._state["llm_mode"] = True
    s.svc._state["unanswered_streak"] = 3
    s.svc._state["last_llm_notify_ts"] = time.time()
    s.svc._state["last_notify_ts"] = time.time()  # 60-min gap not elapsed
    s.findings = [(_task(9), "任务 task-9… 停滞")]
    s.brief = "☀️ 今日简报"
    r = s.svc.beat()  # no force: neither mute nor the gap gates the brief

    assert s.calls["card"] == ["☀️ 今日简报"]
    assert r["silent"] is False
    assert r["notified"] is False  # LLM stayed muted
    assert r["muted"] is True
    assert s.calls["llm"] == []
    assert s.calls["notify"] == []


def test_stage_upgrade_counts_as_a_new_finding(isolated_heartbeat, monkeypatch):
    """W2: a stalled task escalating stage 1 -> 4 keeps the same task_id,
    so the id must carry the stage (``task#stageN``) — otherwise the
    escalation is never re-surfaced.  Drives the REAL _findings_with_ids
    through a stubbed _get_stalled_tasks (other sources are empty under
    the fixture's temp data dir)."""
    from packages.kernel import stalled_recovery as sr

    svc = isolated_heartbeat.HeartbeatService()
    monkeypatch.setattr(svc, "_daily_brief", lambda: None)
    monkeypatch.setattr(svc, "_llm_directed_brief", lambda lines: ("请看一眼", 0))
    monkeypatch.setattr(svc, "_notify", lambda m: None)
    monkeypatch.setattr(svc, "_emit_brief_card", lambda b: None)
    svc._state["llm_mode"] = True

    monkeypatch.setattr(sr, "_get_stalled_tasks", lambda: [
        {"task_id": _task(1), "stage": 1, "elapsed_s": 900, "loop": False},
    ])
    r1 = svc.beat(force=True)
    assert r1["notified"] is True
    assert r1["new_findings"] == 1
    assert svc._state["last_findings_ids"] == [f"{_task(1)}#stage1"]

    # same task escalates 1 -> 4: the id changes, so it is new again and
    # the LLM is consulted a second time
    monkeypatch.setattr(sr, "_get_stalled_tasks", lambda: [
        {"task_id": _task(1), "stage": 4, "elapsed_s": 1800, "loop": False},
    ])
    r2 = svc.beat(force=True)
    assert r2["new_findings"] == 1
    assert r2["notified"] is True
    assert svc._state["last_findings_ids"] == [f"{_task(1)}#stage4"]


def test_beat_is_not_reentrant(isolated_heartbeat):
    """W3: while a beat is in flight (heartbeat thread), a concurrent
    force beat (system_config route) must refuse instead of double-
    sending / jumping the unanswered streak."""
    svc = isolated_heartbeat.HeartbeatService()
    assert svc._beat_lock.acquire(blocking=False)
    try:
        r = svc.beat(force=True)
        assert r["silent"] is True
        assert "in progress" in r["reason"]
    finally:
        svc._beat_lock.release()

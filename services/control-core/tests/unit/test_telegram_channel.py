"""A′9-fix regression: /clip (local clipboard R/W) and the heartbeat
activity hook sit behind the pairing gate — an unpaired stranger can
touch neither.  Fully offline: the clipboard and heartbeat seams are
monkeypatched and delivery is dependency-injected (handle_update's DI
contract), so no real clipboard, bot or state file is touched."""

import packages.channels.telegram_channel as tg
from unittest.mock import Mock


def _update(text: str, chat_id: int = 999999) -> dict:
    return {"message": {"chat": {"id": chat_id}, "text": text, "message_id": 7}}


def _callback_update(decision: str, chat_id: int = 999999) -> dict:
    return {
        "callback_query": {
            "data": f"apr:req-1:{decision}",
            "message": {"chat": {"id": chat_id}, "message_id": 7},
        }
    }


def _stub_seams(monkeypatch, *, allowed: bool) -> dict:
    """Stub is_allowed / clipboard / heartbeat hook; return call counters."""
    calls = {"read": 0, "write": 0, "hook": 0}
    monkeypatch.setattr(tg, "is_allowed", lambda chat_id: allowed)

    def _read() -> str:
        calls["read"] += 1
        return "SECRET"

    def _write(content: str) -> bool:
        calls["write"] += 1
        return True

    monkeypatch.setattr(tg, "_read_local_clipboard", _read)
    monkeypatch.setattr(tg, "_write_local_clipboard", _write)

    class _HB:
        def note_user_activity(self) -> None:
            calls["hook"] += 1

    import packages.kernel.heartbeat as hb

    monkeypatch.setattr(hb, "get_heartbeat_service", lambda: _HB())
    return calls


def _run(update: dict, sent: list) -> str | None:
    def _no_goal(goal):
        raise AssertionError("run_goal_fn must not run for /clip")

    return tg.handle_update(
        update,
        send_fn=lambda chat_id, text: sent.append(text) or 1,
        run_goal_fn=_no_goal,
    )


def test_clip_denied_for_unpaired_chat(monkeypatch):
    calls = _stub_seams(monkeypatch, allowed=False)
    sent: list[str] = []

    assert _run(_update("/clip"), sent) == "denied"
    assert calls["read"] == 0
    assert calls["write"] == 0
    assert calls["hook"] == 0  # a stranger must not reset the streak
    assert sent and "未配对" in sent[0]

    # the write variant is equally gated
    assert _run(_update("/clip hello"), sent) == "denied"
    assert calls["write"] == 0


def test_clip_read_for_paired_chat_and_hook_fires(monkeypatch):
    calls = _stub_seams(monkeypatch, allowed=True)
    sent: list[str] = []

    assert _run(_update("/clip"), sent) == "clip_read"
    assert calls["read"] == 1
    assert "SECRET" in sent[-1]
    assert calls["hook"] == 1  # paired activity still counts


def test_approval_button_denied_for_unpaired_chat(monkeypatch):
    """A′9-fix2: an unpaired chat pressing the approve button must not
    resolve the approval — the resolve sits behind the pairing gate."""
    calls = _stub_seams(monkeypatch, allowed=False)
    sent: list[str] = []
    resolve = Mock()

    outcome = tg.handle_update(
        _callback_update("approve"),
        send_fn=lambda chat_id, text: sent.append(text) or 1,
        run_goal_fn=lambda goal: None,
        resolve_approval_fn=resolve,
    )

    assert outcome == "denied"
    resolve.assert_not_called()  # a stranger must not approve high-risk actions
    assert calls["hook"] == 0  # and must not reset the streak either
    assert sent and "未授权" in sent[0]

"""Rollout Recorder — append-only JSONL task event logs (D3).

Codex rollout pattern (recorder.rs): every task writes an append-only
JSONL file so any historical run can be replayed/audited later. v1
records lifecycle events; resume/fork builds on this foundation later.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TERMINAL_EVENTS = {"task_finished", "task_failed", "task_cancelled"}


def _rollout_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "rollouts"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe(task_id: str) -> str:
    return "".join(c for c in task_id if c.isalnum() or c in "-_")[:64]


def append(task_id: str, event: str, data: dict[str, Any] | None = None) -> None:
    """Append one event to the task's rollout log (best-effort)."""
    try:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "task_id": task_id,
            "event": event,
            "data": data or {},
        }
        with (_rollout_dir() / f"{_safe(task_id)}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("rollout append failed", exc_info=True)


def read(task_id: str) -> list[dict[str, Any]]:
    p = _rollout_dir() / f"{_safe(task_id)}.jsonl"
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def list_rollouts() -> list[dict[str, Any]]:
    out = []
    for p in sorted(_rollout_dir().glob("*.jsonl"), reverse=True):
        lines = p.read_text(encoding="utf-8").splitlines()
        if not lines:
            continue
        first = last = None
        try:
            first = json.loads(lines[0])
            last = json.loads(lines[-1])
        except Exception:
            pass
        out.append({
            "task_id": p.stem,
            "events": len(lines),
            "first_ts": (first or {}).get("ts"),
            "last_ts": (last or {}).get("ts"),
            "last_event": (last or {}).get("event"),
            "finished": (last or {}).get("event") in TERMINAL_EVENTS,
        })
    return out[:200]


def find_interrupted() -> list[dict[str, Any]]:
    """E6 recovery slice: rollout logs that never reached a terminal event
    — tasks likely killed by a crash/restart. Surfaced by the heartbeat."""
    out = []
    for info in list_rollouts():
        if not info["finished"] and info["events"] >= 2:
            out.append(info)
    return out

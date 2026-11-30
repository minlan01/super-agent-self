"""Skill Lifecycle — extract→candidate→approve→stable→demote (N2, myself-agent).

Builds on the existing skill.learn/save tools. After a task completes
successfully, the extractor looks for reusable patterns; candidates need
user approval before they become stable; stable skills that cause task
failures are auto-demoted.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _skills_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "skill_lifecycle"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _meta_path() -> Path:
    return _skills_dir() / "lifecycle.json"


def _load_meta() -> dict[str, Any]:
    try:
        return json.loads(_meta_path().read_text(encoding="utf-8"))
    except Exception:
        return {"candidates": [], "stable": {}, "demoted": {}}


def _save_meta(meta: dict[str, Any]) -> None:
    _meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def extract_from_rollout(task_id: str, goal: str) -> dict[str, Any] | None:
    """N2: after a successful task, extract a candidate skill pattern."""
    from packages.kernel.rollout import read

    events = read(task_id)
    steps = [e for e in events if e.get("event") == "step" and e["data"].get("status") == "completed"]
    if len(steps) < 2:
        return None  # trivial tasks don't make good skills

    tools = [s["data"]["tool"] for s in steps]
    # dedupe consecutive repeats
    pattern: list[str] = []
    for t in tools:
        if not pattern or pattern[-1] != t:
            pattern.append(t)

    candidate = {
        "id": f"cand-{int(time.time() * 1000) % 100000}",
        "task_id": task_id,
        "goal": goal[:200],
        "tool_pattern": pattern,
        "extracted_at": time.strftime("%Y-%m-%d %H:%M"),
        "source": "auto_extract",
    }
    meta = _load_meta()
    meta.setdefault("candidates", []).append(candidate)
    meta["candidates"] = meta["candidates"][-50:]  # cap
    _save_meta(meta)
    logger.info("skill candidate extracted from %s: %s", task_id[:8], "→".join(pattern[:5]))
    return candidate


def approve_candidate(candidate_id: str) -> dict[str, Any] | None:
    """Promote a candidate to stable — the user approves it."""
    meta = _load_meta()
    cand = next((c for c in meta.get("candidates", []) if c["id"] == candidate_id), None)
    if cand is None:
        return None
    meta["candidates"] = [c for c in meta["candidates"] if c["id"] != candidate_id]
    name = cand["goal"][:30].replace(" ", "_")
    meta.setdefault("stable", {})[name] = {
        **cand, "approved_at": time.strftime("%Y-%m-%d %H:%M"),
        "success_count": 0, "fail_count": 0,
    }
    _save_meta(meta)
    return meta["stable"][name]


def record_skill_outcome(name: str, success: bool) -> dict[str, Any] | None:
    """Track a stable skill's outcome; auto-demote after 3 consecutive fails."""
    meta = _load_meta()
    skill = meta.get("stable", {}).get(name)
    if skill is None:
        return None
    if success:
        skill["success_count"] = skill.get("success_count", 0) + 1
        skill["fail_streak"] = 0
    else:
        skill["fail_count"] = skill.get("fail_count", 0) + 1
        skill["fail_streak"] = skill.get("fail_streak", 0) + 1
        if skill["fail_streak"] >= 3:
            # auto-demote
            del meta["stable"][name]
            meta.setdefault("demoted", {})[name] = {
                **skill, "demoted_at": time.strftime("%Y-%m-%d %H:%M"),
                "demote_reason": f"consecutive_failures:{skill['fail_streak']}",
            }
            logger.warning("skill '%s' auto-demoted after %d consecutive failures", name, skill["fail_streak"])
            _save_meta(meta)
            return {"demoted": name}
    _save_meta(meta)
    return meta["stable"].get(name)


def list_lifecycle() -> dict[str, Any]:
    meta = _load_meta()
    return {
        "candidates": meta.get("candidates", []),
        "stable": list(meta.get("stable", {}).values()),
        "demoted": list(meta.get("demoted", {}).values()),
    }

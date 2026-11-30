"""Task Templates — turn successful rollouts into one-click re-runs (F3-6).

skills 体系的任务版：把成功任务的 rollout 存为模板，之后一键重跑
（变量占位符可替换，如 {日期}）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _templates_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "task_templates"
    p.mkdir(parents=True, exist_ok=True)
    return p


def save_from_rollout(task_id: str, name: str) -> dict[str, Any] | None:
    """Create a template from a finished task's rollout + DB goal."""
    from packages.kernel.rollout import read

    events = read(task_id)
    if not events:
        return None
    started = next((e for e in events if e.get("event") == "task_started"), None)
    if started is None:
        return None
    steps = started.get("data", {}).get("goal_steps") or []
    completed = [
        e["data"].get("tool") for e in events
        if e.get("event") == "step" and e.get("data", {}).get("status") == "completed"
    ]
    if not completed:
        return None

    template = {
        "name": name[:60],
        "source_task": task_id,
        "created_at": time.strftime("%Y-%m-%d %H:%M"),
        "steps": steps,
        "completed_tools": completed,
        "run_count": 0,
    }
    p = _templates_dir() / f"{name[:40].replace(' ', '_')}.json"
    p.write_text(json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8")
    return template


def list_templates() -> list[dict[str, Any]]:
    out = []
    for p in sorted(_templates_dir().glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def get_template(name: str) -> dict[str, Any] | None:
    p = _templates_dir() / f"{name[:40].replace(' ', '_')}.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def delete_template(name: str) -> bool:
    p = _templates_dir() / f"{name[:40].replace(' ', '_')}.json"
    if p.is_file():
        p.unlink()
        return True
    return False


def build_goal(template: dict[str, Any], variables: dict[str, str] | None = None) -> str:
    """Build a task goal from the template — step tools guide the planner."""
    steps = template.get("steps", [])
    tools = [s.get("tool", "?") for s in steps]
    goal = f"按模板「{template['name']}」执行（源自任务 {template.get('source_task', '')[:8]}…）：使用工具序列 {'、'.join(tools[:10])} 完成相同目标。"
    if variables:
        goal += " 变量：" + "；".join(f"{k}={v}" for k, v in variables.items())
    return goal


def increment_run(name: str) -> None:
    p = _templates_dir() / f"{name[:40].replace(' ', '_')}.json"
    if p.is_file():
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
            t["run_count"] = t.get("run_count", 0) + 1
            p.write_text(json.dumps(t, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

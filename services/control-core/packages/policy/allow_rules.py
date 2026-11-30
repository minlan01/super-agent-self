"""Always-Allow Rules — user-approved persistent approval exemptions.

Codex "approve and append allow rule" pattern, scoped to the tool level:
when the user ticks "always allow" on an approval card, the rule is
persisted here and the policy engine stops asking for that tool.

Safety: the policy engine only honors rules for tools below high/critical
risk — those always require human approval regardless of stored rules.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_MAX_RULES = 100


def _rules_path() -> Path:
    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "policy_allow_rules.json"


def _load() -> list[dict[str, Any]]:
    p = _rules_path()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(rules: list[dict[str, Any]]) -> None:
    p = _rules_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, p)


def list_rules() -> list[dict[str, Any]]:
    with _LOCK:
        return _load()


def is_always_allowed(tool_name: str) -> bool:
    with _LOCK:
        return any(r.get("tool") == tool_name for r in _load())


def add_rule(tool_name: str, reason: str = "") -> dict[str, Any] | None:
    with _LOCK:
        rules = _load()
        if any(r.get("tool") == tool_name for r in rules):
            return None  # already present
        if len(rules) >= _MAX_RULES:
            return None
        rule = {
            "tool": tool_name,
            "reason": reason[:200],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        rules.append(rule)
        _save(rules)
        return rule


def remove_rule(tool_name: str) -> bool:
    with _LOCK:
        rules = _load()
        remaining = [r for r in rules if r.get("tool") != tool_name]
        if len(remaining) == len(rules):
            return False
        _save(remaining)
        return True

"""Always-Allow Rules — user-approved persistent approval exemptions.

Codex "approve and append allow rule" pattern, scoped to the tool level:
when the user ticks "always allow" on an approval card, the rule is
persisted here and the policy engine stops asking for that tool.

Safety:
  - the policy engine only honors rules for tools below high/critical
    risk — those always require human approval regardless of stored rules;
  - rules are bound to the approving tenant AND to the exact approved
    arguments (``args_hash``, the same digest as
    ``ApprovalRequest.normalized_args_hash``).  A stored rule missing
    either field (legacy format) never matches — fail closed, so a stale
    global rule cannot silently exempt a tool.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import structlog

_LOCK = threading.Lock()
_MAX_RULES = 100

logger = structlog.get_logger()


def _rules_path() -> Path:
    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "policy_allow_rules.json"


def compute_args_hash(args: dict[str, Any]) -> str:
    """Digest of tool args — mirrors ``Orchestrator._compute_args_hash`` so
    stored rules bind to the same normalization the approval request used."""
    raw = json.dumps(args, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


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


def is_always_allowed(
    tool_name: str,
    tenant_id: str,
    args_hash: str,
) -> bool:
    """Match a rule only when tool, tenant AND args digest all agree.

    Legacy rules (pre tenant/args binding) lack the fields and therefore
    never match — fail closed.
    """
    with _LOCK:
        return any(
            r.get("tool") == tool_name
            and r.get("tenant_id") == tenant_id
            and r.get("args_hash") == args_hash
            for r in _load()
        )


def add_rule(
    tool_name: str,
    reason: str = "",
    tenant_id: str | None = None,
    args_hash: str | None = None,
) -> dict[str, Any] | None:
    if not tenant_id or not args_hash:
        # Fail closed: an unbound rule would exempt the tool everywhere.
        logger.warning(
            "Refusing to store always-allow rule for %s without tenant_id/args_hash",
            tool_name,
        )
        return None
    with _LOCK:
        rules = _load()
        if any(
            r.get("tool") == tool_name
            and r.get("tenant_id") == tenant_id
            and r.get("args_hash") == args_hash
            for r in rules
        ):
            return None  # already present
        if len(rules) >= _MAX_RULES:
            return None
        rule = {
            "tool": tool_name,
            "tenant_id": tenant_id,
            "args_hash": args_hash,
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

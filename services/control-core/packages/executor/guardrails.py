"""Failure Guardrails — signature-based loop detection and recovery hints.

Adapted from Hermes Agent's agent/tool_guardrails.py (MIT license), scaled
down for our plan-then-execute executor:

- ``precheck``      blocks a step whose exact (tool, args) signature already
                    failed ``SAME_SIGNATURE_BLOCK`` times — the classic
                    "identical retry loop" the LLM falls into.
- ``should_halt``   stops re-planning entirely once one tool accumulated
                    ``SAME_TOOL_HALT`` failures in a task — replanning around
                    a broken tool is wasted tokens.
- ``recovery_hint`` category-specific guidance injected into the re-plan
                    prompt so the planner changes strategy instead of
                    repeating the failed approach.
- ``failure_summary`` compact failure history for the re-plan prompt.

Pure stdlib; one instance per process is enough (state keyed by task_id).
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# 3rd identical attempt is blocked (2 recorded failures => block)
SAME_SIGNATURE_BLOCK = 2
# after this many failures of ONE tool in a task, stop re-planning entirely
SAME_TOOL_HALT = 6
_MAX_HISTORY_PER_TASK = 50


@dataclass
class FailureRecord:
    tool: str
    signature: str  # sha256[:12] of canonical args
    error: str
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


def _signature(args: dict[str, Any] | None) -> str:
    try:
        canon = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        canon = repr(args)
    return hashlib.sha256(canon.encode("utf-8", "replace")).hexdigest()[:12]


# Recovery hints grouped by tool category/naming. Order matters: first match wins.
_HINT_RULES: list[tuple[tuple[str, ...], str]] = [
    (
        ("shell", "terminal", "cmd", "powershell", "code_run", "code.exec"),
        "The shell/code step failed. Diagnose first: check the exact error text. "
        "Prefer simpler commands, absolute paths, and verify the target exists "
        "(e.g. list the directory) before acting. If the environment lacks the "
        "tool binary, switch to a different tool.",
    ),
    (
        ("file.write", "file.edit", "write_markdown", "file.write_markdown",
         "file_backup", "file_export", "doc_gen"),
        "The file write step failed. Check: parent directory exists (create it "
        "first), the path is allowed by the sandbox whitelist, and the path "
        "uses '/' separators with the correct absolute location. If the tool "
        "rejected an absolute path, retry with the sandbox-approved location.",
    ),
    (
        ("web", "url", "http", "fetch", "extract", "search"),
        "The web step failed. Check the URL is well-formed and reachable; the "
        "URL safety module blocks private/localhost addresses. If extraction "
        "failed, try the search tool to find an alternative source instead.",
    ),
    (
        ("browser", "page", "click", "navigate"),
        "The browser step failed. The page may not have loaded or the selector "
        "is wrong. Retry after a wait, use simpler selectors, or fall back to "
        "web extraction on the URL.",
    ),
    (
        ("message", "notify", "send", "email", "sms", "telegram"),
        "The message/send step failed. Likely no channel is configured. Do not "
        "retry the same send; finish the task and report the undelivered "
        "message in the final answer.",
    ),
]
_DEFAULT_HINT = (
    "The step failed. Read the error message carefully, change the approach "
    "or tool, and do NOT repeat the same arguments unchanged."
)


class FailureGuardrails:
    """Tracks step failures per task; answers block/halt/hint queries."""

    def __init__(self) -> None:
        self._failures: dict[str, deque[FailureRecord]] = defaultdict(deque)
        self._lock = threading.Lock()

    # ── recording ───────────────────────────────────────────────────

    def record_failure(self, task_id: str, tool: str, args: dict[str, Any] | None,
                       error: str | None) -> None:
        rec = FailureRecord(
            tool=tool,
            signature=_signature(args),
            error=(error or "unknown error")[:300],
        )
        with self._lock:
            dq = self._failures[task_id]
            dq.append(rec)
            while len(dq) > _MAX_HISTORY_PER_TASK:
                dq.popleft()

    # ── queries ─────────────────────────────────────────────────────

    def precheck(self, task_id: str, tool: str, args: dict[str, Any] | None) -> tuple[bool, str | None]:
        """Return (blocked, message). Blocks the Nth identical retry loop."""
        sig = _signature(args)
        with self._lock:
            dq = self._failures.get(task_id)
            if not dq:
                return False, None
            same = sum(1 for r in dq if r.tool == tool and r.signature == sig)
        if same >= SAME_SIGNATURE_BLOCK:
            return True, (
                f"Blocked: tool '{tool}' with identical arguments already failed "
                f"{same} times in this task — this looks like a retry loop. "
                "Change the approach or arguments."
            )
        return False, None

    def should_halt(self, task_id: str, tool: str) -> bool:
        with self._lock:
            dq = self._failures.get(task_id)
            if not dq:
                return False
            same_tool = sum(1 for r in dq if r.tool == tool)
        return same_tool >= SAME_TOOL_HALT

    def failure_summary(self, task_id: str, tool: str) -> str:
        """Compact failure history of one tool, for the re-plan prompt."""
        with self._lock:
            dq = self._failures.get(task_id)
            errs = [r.error for r in (dq or []) if r.tool == tool][:-6:-1]
        if not errs:
            return ""
        lines = [f"Tool '{tool}' has failed {len(errs)} time(s) in this task. Recent errors:"]
        lines += [f"- {e}" for e in errs]
        return "\n".join(lines)

    # ── hints ───────────────────────────────────────────────────────

    @staticmethod
    def recovery_hint(tool: str) -> str:
        t = tool.lower()
        for keys, hint in _HINT_RULES:
            if any(k in t for k in keys):
                return hint
        return _DEFAULT_HINT

    def clear_task(self, task_id: str) -> None:
        with self._lock:
            self._failures.pop(task_id, None)


_guardrails: FailureGuardrails | None = None


def get_guardrails() -> FailureGuardrails:
    global _guardrails
    if _guardrails is None:
        _guardrails = FailureGuardrails()
    return _guardrails

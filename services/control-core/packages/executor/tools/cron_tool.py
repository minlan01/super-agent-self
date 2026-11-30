"""Cron Tool — Schedule, list, and delete recurring tasks.

Activates the existing packages/cron package by exposing it as a tool.
The agent can schedule future tasks in natural language.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _cron_store_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR", "")
    p = Path(data) / "cron" / "jobs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("[]", encoding="utf-8")
    return p


def _load_jobs() -> list[dict]:
    try:
        return json.loads(_cron_store_path().read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_jobs(jobs: list[dict]) -> None:
    _cron_store_path().write_text(
        json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@tool_registry.register(
    category="system",
    risk_level="medium",
    emoji="⏰",
    params_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "delete", "enable", "disable"],
                "description": "Action to perform",
            },
            "goal": {
                "type": "string",
                "description": "For create: what to do at the scheduled time",
            },
            "schedule": {
                "type": "string",
                "description": (
                    "For create: when to run. "
                    "Formats: 'every 5m', 'every 1h', 'every 1d', "
                    "'at 2026-01-01 09:00', 'cron 0 9 * * *'"
                ),
            },
            "name": {
                "type": "string",
                "description": "Optional friendly name",
            },
            "job_id": {
                "type": "string",
                "description": "For delete/enable/disable: the job ID",
            },
        },
        "required": ["action"],
    },
)
class CronTool(ToolBase):
    """Manage scheduled/recurring tasks."""

    name = "cron"
    description = (
        "Schedule recurring or one-time tasks. "
        "Actions: create (goal + schedule), list, delete (job_id), "
        "enable/disable (job_id). "
        "Schedule formats: 'every 5m', 'every 1h', 'every 1d', "
        "'at 2026-01-01 09:00', 'cron 0 9 * * *'"
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        action = str(args.get("action", "")).lower()

        if action == "create":
            return self._create(args)
        elif action == "list":
            return self._list()
        elif action == "delete":
            return self._delete(args)
        elif action == "enable":
            return self._toggle(args, True)
        elif action == "disable":
            return self._toggle(args, False)
        else:
            return ToolResult(success=False, error=f"Unknown action: {action}")

    def _create(self, args: dict) -> ToolResult:
        import uuid
        from datetime import datetime, timezone

        goal = str(args.get("goal", "")).strip()
        schedule = str(args.get("schedule", "")).strip()
        name = str(args.get("name", "")).strip() or goal[:50]

        if not goal:
            return ToolResult(success=False, error="goal is required for create")
        if not schedule:
            return ToolResult(success=False, error="schedule is required for create")

        # Validate schedule format
        valid_prefixes = ("every ", "at ", "cron ")
        if not any(schedule.lower().startswith(p) for p in valid_prefixes):
            return ToolResult(
                success=False,
                error=f"Invalid schedule '{schedule}'. Use: every 5m / every 1h / every 1d / at YYYY-MM-DD HH:MM / cron <expr>",
            )

        jobs = _load_jobs()
        job = {
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "goal": goal,
            "schedule": schedule,
            "enabled": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_run": None,
        }
        jobs.append(job)
        _save_jobs(jobs)

        return ToolResult(
            success=True,
            output=f"⏰ Scheduled task created:\n  ID: {job['id']}\n  Name: {name}\n  Schedule: {schedule}\n  Goal: {goal}",
        )

    def _list(self) -> ToolResult:
        jobs = _load_jobs()
        if not jobs:
            return ToolResult(success=True, output="No scheduled tasks. Use cron create to add one.")

        lines = [f"Scheduled tasks ({len(jobs)}):"]
        for j in jobs:
            status = "✅" if j.get("enabled") else "⏸"
            last = j.get("last_run") or "never"
            lines.append(
                f"  {status} [{j['id']}] {j['name']}\n"
                f"     Schedule: {j['schedule']} | Last run: {last}"
            )

        return ToolResult(success=True, output="\n".join(lines))

    def _delete(self, args: dict) -> ToolResult:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return ToolResult(success=False, error="job_id is required for delete")

        jobs = _load_jobs()
        remaining = [j for j in jobs if j.get("id") != job_id]
        if len(remaining) == len(jobs):
            return ToolResult(success=False, error=f"Job not found: {job_id}")

        _save_jobs(remaining)
        return ToolResult(success=True, output=f"Deleted job {job_id}")

    def _toggle(self, args: dict, enable: bool) -> ToolResult:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return ToolResult(success=False, error="job_id is required")

        jobs = _load_jobs()
        for j in jobs:
            if j.get("id") == job_id:
                j["enabled"] = enable
                _save_jobs(jobs)
                action = "enabled" if enable else "disabled"
                return ToolResult(success=True, output=f"Job {job_id} {action}")
        return ToolResult(success=False, error=f"Job not found: {job_id}")

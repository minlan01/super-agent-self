"""Checkpoint Tool — list/restore automatic pre-write snapshots.

Adapted from Hermes Agent's checkpoint model (MIT license). Snapshots are
taken automatically by the executor before write-type steps; this tool lets
the agent (or a recovery plan) inspect and restore them.

- list:    show checkpoints of the current task
- restore: copy a checkpoint's files back (a safety snapshot is taken first,
           so a wrong restore can itself be undone by restoring again)
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.kernel.checkpoint import get_checkpoint_manager
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="file",
    risk_level="medium",
    emoji="⏮️",
    params_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "restore"],
                "description": "list checkpoints, or restore one (default list)",
            },
            "checkpoint_id": {
                "type": "string",
                "description": "Required for action=restore: the checkpoint id from list",
            },
        },
    },
)
class CheckpointTool(ToolBase):
    """Inspect and restore automatic pre-write snapshots for the current task."""

    name = "checkpoint"
    description = (
        "List or restore file snapshots taken automatically before each write "
        "step of this task. Use action=list to see them; action=restore with "
        "checkpoint_id to roll files back. A safety snapshot is taken before "
        "every restore, so restoring twice can undo a restore."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        mgr = get_checkpoint_manager()
        task_id = getattr(context, "task_id", "") or "default"
        action = str(args.get("action", "list")).lower()

        if action == "list":
            ckpts = mgr.list_checkpoints(task_id)
            if not ckpts:
                return ToolResult(
                    success=True,
                    output="No checkpoints for this task yet. Snapshots are taken "
                           "automatically before write-type steps.",
                )
            lines = [f"Checkpoints for task {task_id} (newest first):"]
            for c in ckpts:
                lines.append(
                    f"- {c['id']} | {c['ts']} | {c['label']} | {c['file_count']} file(s)"
                )
            return ToolResult(success=True, output="\n".join(lines))

        if action == "restore":
            ckpt_id = str(args.get("checkpoint_id", "")).strip()
            if not ckpt_id:
                return ToolResult(success=False, error="checkpoint_id is required for restore")
            result = mgr.restore(task_id, ckpt_id)
            if not result.get("success"):
                return ToolResult(
                    success=False,
                    error="; ".join(result.get("errors", [])) or "restore failed",
                )
            return ToolResult(
                success=True,
                output=f"Restored {len(result['restored'])} file(s) from checkpoint {ckpt_id}.",
                artifacts=result["restored"],
            )

        return ToolResult(success=False, error=f"unknown action: {action}")

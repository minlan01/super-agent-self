"""File Backup/Restore — snapshot files before modification, restore on demand.

Simplified from Hermes checkpoint_manager concept.
Creates timestamped backups in a dedicated directory, allows rollback.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _backup_dir() -> Path:
    import os

    p = Path(os.environ.get("ZCODE_DATA_DIR", "")) / "backups"
    p.mkdir(parents=True, exist_ok=True)
    return p


@tool_registry.register(
    category="file",
    risk_level="low",
    emoji="📦",
    params_schema={
        "type": "object",
        "required": ["action"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["backup", "restore", "list"],
                "description": "What to do",
            },
            "path": {
                "type": "string",
                "description": "File path to backup or restore",
            },
            "backup_id": {
                "type": "string",
                "description": "For restore: backup ID from list",
            },
        },
    },
)
class FileBackupTool(ToolBase):
    """Backup files before modification, restore when needed."""

    name = "file.backup"
    description = (
        "Backup/restore files. Actions: backup (path), restore (backup_id), "
        "list (all backups). Use backup before modifying important files."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        action = str(args.get("action", "")).lower()

        if action == "backup":
            return self._backup(args)
        elif action == "restore":
            return self._restore(args)
        elif action == "list":
            return self._list()
        return ToolResult(success=False, error=f"Unknown action: {action}")

    def _backup(self, args: dict) -> ToolResult:
        path_str = str(args.get("path", "")).strip()
        if not path_str:
            return ToolResult(success=False, error="path is required for backup")

        src = Path(path_str)
        if not src.exists():
            return ToolResult(success=False, error=f"File not found: {path_str}")

        # Create backup with timestamp
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup_id = f"{src.stem}_{timestamp}"
        backup_path = _backup_dir() / backup_id

        try:
            if src.is_file():
                shutil.copy2(str(src), str(backup_path))
            elif src.is_dir():
                shutil.copytree(str(src), str(backup_path))
            else:
                return ToolResult(success=False, error=f"Unsupported type: {src}")
        except PermissionError:
            return ToolResult(success=False, error=f"Permission denied: {path_str}")
        except Exception as e:
            return ToolResult(success=False, error=f"Backup failed: {e}")

        # Store metadata
        meta_file = _backup_dir() / f"{backup_id}.meta"
        meta_file.write_text(
            f"source={src.absolute()}\n"
            f"backup_id={backup_id}\n"
            f"created={datetime.now(UTC).isoformat()}\n"
            f"size={backup_path.stat().st_size if backup_path.is_file() else 'dir'}\n",
            encoding="utf-8",
        )

        return ToolResult(
            success=True,
            output=f"📦 Backup created: {backup_id}\n  Source: {src}\n  Location: {backup_path}",
        )

    def _restore(self, args: dict) -> ToolResult:
        backup_id = str(args.get("backup_id", "")).strip()
        if not backup_id:
            return ToolResult(success=False, error="backup_id is required for restore")

        backup_path = _backup_dir() / backup_id
        meta_file = _backup_dir() / f"{backup_id}.meta"

        if not backup_path.exists():
            return ToolResult(success=False, error=f"Backup not found: {backup_id}")

        # Read source path from metadata
        if meta_file.exists():
            for line in meta_file.read_text(encoding="utf-8").split("\n"):
                if line.startswith("source="):
                    source_path = Path(line.split("=", 1)[1].strip())
                    break
            else:
                return ToolResult(success=False, error="Backup metadata corrupted")
        else:
            return ToolResult(success=False, error="Backup metadata missing")

        try:
            if backup_path.is_file():
                source_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(backup_path), str(source_path))
            elif backup_path.is_dir():
                if source_path.exists():
                    shutil.rmtree(str(source_path))
                shutil.copytree(str(backup_path), str(source_path))
        except Exception as e:
            return ToolResult(success=False, error=f"Restore failed: {e}")

        return ToolResult(
            success=True,
            output=f"✅ Restored {backup_id} → {source_path}",
        )

    def _list(self) -> ToolResult:
        backups = sorted(_backup_dir().glob("*.meta"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not backups:
            return ToolResult(success=True, output="No backups yet. Use file.backup to create one.")

        lines = [f"Backups ({len(backups)}):"]
        for meta in backups[:20]:  # Show last 20
            content = meta.read_text(encoding="utf-8")
            backup_id = ""
            source = ""
            created = ""
            for line in content.split("\n"):
                if line.startswith("backup_id="):
                    backup_id = line.split("=", 1)[1]
                elif line.startswith("source="):
                    source = line.split("=", 1)[1]
                elif line.startswith("created="):
                    created = line.split("=", 1)[1][:19]

            lines.append(f"  📦 [{backup_id}] {source}")
            lines.append(f"     Created: {created}")

        return ToolResult(success=True, output="\n".join(lines))

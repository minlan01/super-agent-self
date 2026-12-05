"""File Export Tool 鈥?copies a file from sandbox workspace to user-specified location.

Implements present_files functionality (Doubao/WorkBuddy inspired).
High risk: requires approval because it writes outside the sandbox.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult

logger = logging.getLogger(__name__)


class FileExportTool(ToolBase):
    """Export a file from the sandbox to a user-accessible location."""

    name = "file.export"
    description = "Copy a file from the sandbox workspace to a user-specified directory. Requires approval."
    risk_level = "high"  # Writes outside sandbox

    parameters = {
        "type": "object",
        "properties": {
            "source_path": {
                "type": "string",
                "description": "Path of the file in the sandbox workspace",
            },
            "dest_dir": {
                "type": "string",
                "description": "Destination directory (e.g., C:\\Users\\user\\Desktop)",
            },
            "new_name": {
                "type": "string",
                "description": "Optional new filename (defaults to original name)",
            },
        },
        "required": ["source_path", "dest_dir"],
    }

    async def execute(self, args: dict, context=None) -> ToolResult:
        source = args.get("source_path", "")
        dest_dir = args.get("dest_dir", "")
        new_name = args.get("new_name")

        if not source or not dest_dir:
            return ToolResult(
                success=False,
                error="source_path and dest_dir are required",
            )

        src = Path(source)
        if not src.is_absolute():
            # Resolve relative to workspace
            src = Path(self.workspace_root) / source if hasattr(self, "workspace_root") else Path(source)

        if not src.exists():
            return ToolResult(success=False, error=f"Source file not found: {src}")

        dst_dir = Path(dest_dir)
        if not dst_dir.exists():
            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return ToolResult(
                    success=False,
                    error=f"Cannot create destination directory: {e}",
                )

        dst = dst_dir / (new_name or src.name)

        try:
            shutil.copy2(str(src), str(dst))
            size_bytes = dst.stat().st_size
        except PermissionError:
            return ToolResult(
                success=False,
                error=f"Permission denied writing to {dst_dir}. Check the path.",
            )
        except Exception as e:
            return ToolResult(success=False, error=f"Export failed: {e}")

        # Returned from outside the try: a failure while building this result
        # must surface as a real exception, not as "Export failed".
        return ToolResult(
            success=True,
            output=f"File exported to: {dst} ({size_bytes} bytes)",
            artifacts=[str(dst)],
        )

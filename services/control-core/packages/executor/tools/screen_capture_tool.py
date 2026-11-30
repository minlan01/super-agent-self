"""Screen Capture Tool — take a full-screen screenshot (E9).

PowerShell + System.Drawing CopyFromScreen, saved to the data directory.
The vision.analyze tool consumes the returned path ("帮我看下我屏幕").
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_PS_SCRIPT = (
    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
    "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
    "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
    "$g=[System.Drawing.Graphics]::FromImage($bmp);"
    "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
    "$bmp.Save($env:ZCODE_SHOT_PATH,[System.Drawing.Imaging.ImageFormat]::Png);"
    "$g.Dispose();$bmp.Dispose()"
)


def _capture(out_path: Path) -> None:
    import os
    import subprocess

    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["ZCODE_SHOT_PATH"] = str(out_path)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", _PS_SCRIPT],
        capture_output=True, timeout=20, env=env,
        creationflags=0x08000000,
    )
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(
            f"capture failed: {proc.stdout.decode('utf-8', errors='replace')[-200:]}"
        )


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="🖥",
    params_schema={
        "type": "object",
        "properties": {},
    },
)
class ScreenCaptureTool(ToolBase):
    """Capture the current screen to a PNG and return its path."""

    name = "screen.capture"
    description = (
        "Take a full-screen screenshot and return the saved PNG path. "
        "Combine with vision.analyze when the user asks to look at their "
        "screen ('看看我屏幕/屏幕上是什么')."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        import os

        data_dir = os.environ.get("ZCODE_DATA_DIR") or str(
            Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
        )
        out = Path(data_dir) / "screenshots" / f"screen-{int(time.time())}.png"
        try:
            await asyncio.to_thread(_capture, out)
        except Exception as e:
            return ToolResult(success=False, error=str(e))
        return ToolResult(
            success=True,
            output=f"Screenshot saved: {out}",
            artifacts=[str(out)],
        )

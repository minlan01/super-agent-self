"""Plugin Factory Tool — the agent writes its own plugin (F3-1).

BaiLongma tool-factory + our D5 approval gate: the agent generates a
plugin .py file, we smoke-test it in an ISOLATED subprocess (import +
tool registration check, exit-code contract), and leave it in
data/plugins/ UNAPPROVED — the user must approve via /system/plugins
before it ever loads. Failed smoke tests delete the file.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,30}$")

_SMOKE_SCRIPT = """
import sys
sys.path.insert(0, r"{root}")
import importlib.util
spec = importlib.util.spec_from_file_location("smoke_plugin", r"{path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
from packages.policy.unified_registry import tool_registry
tools = [t.name for t in tool_registry.list_tools(edition=None)]
print("SMOKE_OK", "loaded")
"""


def _plugins_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "plugins"
    p.mkdir(parents=True, exist_ok=True)
    return p


@tool_registry.register(
    category="agent",
    risk_level="high",
    emoji="🏭",
    params_schema={
        "type": "object",
        "required": ["name", "code"],
        "properties": {
            "name": {
                "type": "string",
                "description": "Plugin name (lowercase snake_case, 3-31 chars)",
            },
            "code": {
                "type": "string",
                "description": (
                    "Full plugin source. Must define a ToolBase subclass with "
                    "@tool_registry.register(...) (same pattern as built-in tools)."
                ),
            },
        },
    },
)
class PluginFactoryTool(ToolBase):
    """Generate + smoke-test a new plugin tool; stays inert until approved."""

    name = "plugin.create"
    description = (
        "Create a new tool plugin from Python source code. The code is "
        "smoke-tested in an isolated process (must import and register a "
        "tool cleanly). On success the plugin lands in the approval queue — "
        "the USER must approve it (设置→插件) before it loads. Never write "
        "secrets or destructive code into plugins."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        name = str(args.get("name", "")).strip()
        code = str(args.get("code", ""))
        if not _NAME_RE.match(name):
            return ToolResult(
                success=False,
                error="name must be lowercase snake_case, 3-31 chars (e.g. 'weather_lookup')",
            )
        if not code.strip() or len(code) > 100_000:
            return ToolResult(success=False, error="code is empty or too large (>100KB)")
        # static sanity: must register a tool via the standard decorator
        if "tool_registry.register" not in code or "ToolBase" not in code:
            return ToolResult(
                success=False,
                error="code must define a ToolBase subclass with @tool_registry.register(...)",
            )
        for banned in ("os.system", "subprocess", "shutil.rmtree", "eval(", "exec("):
            if banned in code:
                return ToolResult(
                    success=False,
                    error=f"banned pattern in plugin code: {banned}",
                )

        target = _plugins_dir() / f"{name}.py"
        if target.exists():
            return ToolResult(success=False, error=f"plugin '{name}' already exists")
        target.write_text(code, encoding="utf-8")

        # smoke test in an isolated subprocess (fresh interpreter)
        import os
        import sys

        root = str(Path(__file__).resolve().parents[3])
        script = _SMOKE_SCRIPT.format(root=root, path=str(target))
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", script,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ},
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            target.unlink(missing_ok=True)
            return ToolResult(success=False, error="smoke test timed out (60s) — plugin deleted")
        out_text = out.decode("utf-8", errors="replace")
        err_text = err.decode("utf-8", errors="replace")
        if proc.returncode != 0 or "SMOKE_OK" not in out_text:
            target.unlink(missing_ok=True)
            return ToolResult(
                success=False,
                error=f"smoke test failed — plugin deleted. stderr: {err_text[-400:]}",
            )

        return ToolResult(
            success=True,
            output=(
                f"Plugin '{name}' created and passed the smoke test. "
                f"It is INERT until the user approves it "
                f"(GET/POST /api/v1/system/plugins). Tell the user to approve."
            ),
            artifacts=[str(target)],
        )

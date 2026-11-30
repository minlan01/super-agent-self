"""Code Execution Tool — write and run Python code in a sandbox.

Adapted from Hermes Agent's code_execution_tool.py.
Executes Python code in an isolated subprocess with timeout and output capture.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

MAX_OUTPUT_CHARS = 10000
DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 120

# Block dangerous imports for safety
FORBIDDEN_IMPORTS = {
    "shutil.rmtree",
    "os.system",
    "subprocess.Popen",
    "ctypes.windll",
    "ctypes.cdll",
}


@tool_registry.register(
    category="development",
    risk_level="medium",
    emoji="🐍",
    params_schema={
        "type": "object",
        "required": ["code"],
        "properties": {
            "code": {
                "type": "string",
                "description": "Python code to execute. Output via print() or expression result.",
            },
            "timeout": {
                "type": "integer",
                "description": f"Timeout in seconds (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT})",
                "minimum": 1,
                "maximum": MAX_TIMEOUT,
            },
        },
    },
)
class CodeRunTool(ToolBase):
    """Execute Python code in an isolated subprocess."""

    name = "code.run"
    description = (
        "Execute Python code and return the output. The code runs in a fresh "
        "subprocess with a timeout. Use print() to produce output. "
        "Available: standard library + json/math/datetime/collections/itertools."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        code = args.get("code", "")
        timeout = min(int(args.get("timeout", DEFAULT_TIMEOUT)), MAX_TIMEOUT)

        if not code.strip():
            return ToolResult(success=False, error="No code provided")

        # Basic safety check
        for pattern in FORBIDDEN_IMPORTS:
            if pattern in code:
                return ToolResult(
                    success=False,
                    error=f"Forbidden operation detected: {pattern}. "
                          "Use safer alternatives.",
                )

        # Write to temp file
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        ) as f:
            f.write(code)
            script_path = Path(f.name)

        try:
            import sys

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(script_path.parent),
            )

            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )

            output_parts = []
            if stdout:
                out = stdout.decode("utf-8", errors="replace")[:MAX_OUTPUT_CHARS]
                output_parts.append(out)
            if stderr:
                err = stderr.decode("utf-8", errors="replace")[:MAX_OUTPUT_CHARS]
                output_parts.append(f"[stderr]\n{err}")

            output = "\n".join(output_parts) or "(no output)"

            return ToolResult(
                success=proc.returncode == 0,
                output=output,
                error=f"Exit code {proc.returncode}" if proc.returncode != 0 else None,
            )

        except asyncio.TimeoutError:
            return ToolResult(
                success=False,
                error=f"Code execution timed out after {timeout}s",
            )
        except Exception as e:
            return ToolResult(success=False, error=f"Execution failed: {e}")
        finally:
            script_path.unlink(missing_ok=True)

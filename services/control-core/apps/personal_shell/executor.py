"""Personal shell CLI output — render tool execution results to the console."""

from __future__ import annotations

import logging
from typing import Any

from rich.console import Console
from rich.panel import Panel

logger = logging.getLogger(__name__)
console = Console()


def display_result(result: dict[str, Any], tool_name: str) -> None:
    """Render a tool execution result to the console."""
    if result["success"]:
        output = result.get("output")
        output_str = str(output) if output is not None else "(no output)"
        console.print(Panel(
            output_str[:2000],
            title=f"[green]{tool_name}[/] — Success",
            border_style="green",
        ))
        artifacts = result.get("artifacts", [])
        if artifacts:
            console.print(f"[dim]Artifacts: {', '.join(artifacts)}[/]")
    else:
        error = result.get("error", "Unknown error")
        console.print(Panel(
            error,
            title=f"[red]{tool_name}[/] — Failed",
            border_style="red",
        ))

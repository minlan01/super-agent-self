"""SuperSelf MCP Server — expose the agent's tools over the Model Context
Protocol (stdio JSON-RPC), so other agents (Claude Code / ZCode / any MCP
client) can drive this machine's assistant (F2-2, Codex codex-mcp idea).

Run: python scripts/mcp_server.py   (spawned by the MCP client; one JSON
message per line on stdin/stdout per the stdio transport).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
import os

os.environ.setdefault("ZCODE_API_PROFILE", os.environ.get("ZCODE_API_PROFILE", "desktop"))
if not os.environ.get("ZCODE_DATA_DIR"):
    os.environ["ZCODE_DATA_DIR"] = os.path.join(
        os.environ.get("LOCALAPPDATA", str(Path.home())), "zcode"
    )

sys.path.insert(0, str(ROOT))

PROTOCOL_VERSION = "2024-11-05"

# Safe-for-external exposure: read-only / low-risk categories only.
# Enforced for both listing and calling (tools/call must not reach tools
# that tools/list hides).
_ALLOWED_PREFIXES = (
    "file.read", "file.search", "file.locate", "file.list", "file.summarize",
    "file.diff", "web.search", "web.extract", "session_search", "doc.search",
    "software.list", "clipboard.read", "screen.capture", "context.recall",
    "todo", "clarify", "ui.card",
)


def _list_tools() -> list[dict[str, Any]]:
    import packages.executor.tools._auto_import  # noqa: F401
    from packages.policy.unified_registry import tool_registry

    out = []
    for t in tool_registry.list_tools(edition=None, enabled_only=True):
        if not t.name.startswith(_ALLOWED_PREFIXES):
            continue
        out.append({
            "name": t.name,
            "description": t.description,
            "inputSchema": t.params_schema or {"type": "object", "properties": {}},
        })
    return out


async def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    import packages.executor.tools._auto_import  # noqa: F401
    from packages.executor.tools.base import ExecutionContext
    from packages.policy.unified_registry import tool_registry

    if not name.startswith(_ALLOWED_PREFIXES):
        return {"content": [{"type": "text", "text": f"tool not exposed over MCP: {name}"}], "isError": True}

    tool = tool_registry.get_tool_instance(name)
    if tool is None:
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    ctx = ExecutionContext(
        task_id=f"mcp-{int(__import__('time').time())}", step_id="mcp",
        edition="personal", principal_id="mcp-client",
    )
    result = await tool.execute(arguments or {}, ctx)
    text = (str(result.output) if result.success else f"ERROR: {result.error}") or ""
    return {"content": [{"type": "text", "text": text}], "isError": not result.success}


async def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "superself-agent", "version": "1.0.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _list_tools()}}
    if method == "tools/call":
        params = message.get("params") or {}
        result = await _call_tool(str(params.get("name", "")), params.get("arguments") or {})
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if msg_id is not None:
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }
    return None


def main() -> None:
    """Synchronous stdin loop — asyncio pipes on Windows stdio hang, so we
    block on readline() and run each request's async part in a fresh loop."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            response = asyncio.run(handle(message))
        except Exception as exc:
            response = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "error": {"code": -32603, "message": f"internal error: {exc}"},
            }
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()

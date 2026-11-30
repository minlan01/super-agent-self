"""MCP Connect — connect to external MCP (Model Context Protocol) servers.

Activates the mcp package. MCP servers provide additional tools
(e.g., database access, external APIs, custom hardware).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _mcp_config_path() -> Path:
    import os

    return Path(os.environ.get("ZCODE_DATA_DIR", "")) / "mcp_servers.json"


def _load_servers() -> dict:
    p = _mcp_config_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_servers(servers: dict) -> None:
    _mcp_config_path().write_text(
        json.dumps(servers, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@tool_registry.register(
    category="system",
    risk_level="medium",
    emoji="🔌",
    params_schema={
        "type": "object",
        "required": ["action"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["connect", "list", "disconnect", "tools"],
                "description": "What to do",
            },
            "server_name": {
                "type": "string",
                "description": "Name for the MCP server",
            },
            "command": {
                "type": "string",
                "description": "For connect: command to launch the MCP server (e.g., 'npx @modelcontextprotocol/server-sqlite')",
            },
            "url": {
                "type": "string",
                "description": "For connect: URL of remote MCP server (alternative to command)",
            },
        },
    },
)
class McpConnectTool(ToolBase):
    """Connect to and manage MCP servers."""

    name = "mcp.connect"
    description = (
        "Connect to MCP (Model Context Protocol) servers for additional tools. "
        "Actions: connect (name+command/url), list, disconnect (name), "
        "tools (list available tools from connected servers)."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        action = str(args.get("action", "")).lower()

        if action == "connect":
            return self._connect(args)
        elif action == "list":
            return self._list()
        elif action == "disconnect":
            return self._disconnect(args)
        elif action == "tools":
            return self._tools()
        return ToolResult(success=False, error=f"Unknown action: {action}")

    def _connect(self, args: dict) -> ToolResult:
        name = str(args.get("server_name", "")).strip()
        command = str(args.get("command", "")).strip()
        url = str(args.get("url", "")).strip()

        if not name:
            return ToolResult(success=False, error="server_name is required")
        if not command and not url:
            return ToolResult(success=False, error="Either command or url is required")

        servers = _load_servers()

        server_config: dict[str, Any] = {"name": name, "connected": True}
        if command:
            server_config["type"] = "stdio"
            server_config["command"] = command
        if url:
            server_config["type"] = "sse"
            server_config["url"] = url

        servers[name] = server_config
        _save_servers(servers)

        return ToolResult(
            success=True,
            output=f"🔌 MCP server '{name}' registered ({server_config['type']}).\n"
                   f"Use mcp.connect action=tools to see available tools.",
        )

    def _list(self) -> ToolResult:
        servers = _load_servers()
        if not servers:
            return ToolResult(
                success=True,
                output="No MCP servers configured. Use mcp.connect to add one.\n"
                       "Example: mcp.connect action=connect server_name=db command='npx @modelcontextprotocol/server-sqlite'",
            )

        lines = [f"MCP servers ({len(servers)}):"]
        for name, cfg in servers.items():
            status = "✅" if cfg.get("connected") else "❌"
            stype = cfg.get("type", "unknown")
            lines.append(f"  {status} {name} ({stype})")

        return ToolResult(success=True, output="\n".join(lines))

    def _disconnect(self, args: dict) -> ToolResult:
        name = str(args.get("server_name", "")).strip()
        if not name:
            return ToolResult(success=False, error="server_name is required")

        servers = _load_servers()
        if name not in servers:
            return ToolResult(success=False, error=f"Server not found: {name}")

        del servers[name]
        _save_servers(servers)
        return ToolResult(success=True, output=f"Disconnected MCP server: {name}")

    def _tools(self) -> ToolResult:
        servers = _load_servers()
        connected = {k: v for k, v in servers.items() if v.get("connected")}

        if not connected:
            return ToolResult(success=True, output="No connected MCP servers.")

        lines = [f"Tools from {len(connected)} connected MCP servers:"]
        for name, cfg in connected.items():
            lines.append(f"\n  📦 {name}:")
            lines.append(f"     Type: {cfg.get('type', 'unknown')}")
            if cfg.get("command"):
                lines.append(f"     Command: {cfg['command']}")
            if cfg.get("url"):
                lines.append(f"     URL: {cfg['url']}")
            lines.append(f"     (Tool discovery requires server to be running)")

        return ToolResult(success=True, output="\n".join(lines))

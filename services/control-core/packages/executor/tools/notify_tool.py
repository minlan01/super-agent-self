"""Notify Tool — Send desktop notifications to the user.

Activates the notification capability. Works cross-platform:
Windows: PowerShell toast notification
Linux: notify-send
macOS: osascript display notification
"""

from __future__ import annotations

from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.kernel.platform import Platform
from packages.policy.unified_registry import tool_registry


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="🔔",
    params_schema={
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {
                "type": "string",
                "description": "Notification title",
            },
            "message": {
                "type": "string",
                "description": "Notification body text (optional)",
            },
        },
    },
)
class NotifyTool(ToolBase):
    """Send a desktop notification to the user."""

    name = "notify"
    description = (
        "Show a desktop notification. Use for task completion, "
        "approval needed, or important updates."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        title = str(args.get("title", "")).strip()
        message = str(args.get("message", "")).strip()

        if not title:
            return ToolResult(success=False, error="Title is required")

        if Platform.is_windows():
            return await self._notify_windows(title, message)
        elif Platform.is_linux():
            return await self._notify_linux(title, message)
        elif Platform.is_macos():
            return await self._notify_macos(title, message)
        else:
            return ToolResult(success=False, error=f"Notifications not supported on {Platform.name()}")

    async def _notify_windows(self, title: str, message: str) -> ToolResult:
        import asyncio

        escaped_title = title.replace("'", "''")
        escaped_msg = message.replace("'", "''")

        if message:
            ps_cmd = (
                f"[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                f"ContentType = WindowsRuntime] | Out-Null; "
                f"$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                f"[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                f"$texts = $template.GetElementsByTagName('text'); "
                f"$texts.Item(0).AppendChild($template.CreateTextNode('{escaped_title}')) | Out-Null; "
                f"$texts.Item(1).AppendChild($template.CreateTextNode('{escaped_msg}')) | Out-Null; "
                f"$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
                f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('SuperSelf Agent').Show($toast)"
            )
        else:
            ps_cmd = (
                f"[System.Reflection.Assembly]::LoadWithPartialName('System.Windows.Forms'); "
                f"[System.Windows.Forms.MessageBox]::Show('{escaped_msg or escaped_title}', '{escaped_title}')"
            )

        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell.exe", "-NoProfile", "-Command", ps_cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            return ToolResult(success=True, output=f"Notification sent: {title}")
        except Exception as e:
            return ToolResult(success=False, error=f"Windows notification failed: {e}")

    async def _notify_linux(self, title: str, message: str) -> ToolResult:
        import asyncio

        cmd = ["notify-send", title]
        if message:
            cmd.append(message)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=5)
            return ToolResult(success=True, output=f"Notification sent: {title}")
        except FileNotFoundError:
            return ToolResult(success=False, error="notify-send not installed (apt install libnotify-bin)")
        except Exception as e:
            return ToolResult(success=False, error=f"Linux notification failed: {e}")

    async def _notify_macos(self, title: str, message: str) -> ToolResult:
        import asyncio

        escaped_title = title.replace('"', '\\"')
        escaped_msg = message.replace('"', '\\"')

        script = f'display notification "{escaped_msg}" with title "{escaped_title}"'
        try:
            proc = await asyncio.create_subprocess_exec(
                "osascript", "-e", script,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=5)
            return ToolResult(success=True, output=f"Notification sent: {title}")
        except Exception as e:
            return ToolResult(success=False, error=f"macOS notification failed: {e}")

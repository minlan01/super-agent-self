"""Software Tools — list installed software and install via winget.

Adapted from BaiLongma's desktop-scanner.js + software-install.js (MIT
license): the Windows personal assistant's signature capability —
"我电脑有没有装 X" and "帮我装个 QQ".

- software.list:   registry uninstall keys (HKLM+HKCU, 32/64-bit views) +
                   desktop shortcut scan. Read-only, instant.
- software.install: winget install with search-based id resolution.
                   HIGH risk (installs software) — always requires approval;
                   never eligible for always-allow rules.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry


def _registry_programs() -> list[dict[str, str]]:
    import winreg

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, path in roots:
        try:
            key = winreg.OpenKey(hive, path)
        except OSError:
            continue
        with key:
            for i in range(winreg.QueryInfoKey(key)[0]):
                try:
                    sub = winreg.OpenKey(key, winreg.EnumKey(key, i))
                except OSError:
                    continue
                with sub:
                    try:
                        name = winreg.QueryValueEx(sub, "DisplayName")[0]
                    except OSError:
                        continue
                    name = str(name).strip()
                    if not name or name.lower() in seen:
                        continue
                    seen.add(name.lower())
                    try:
                        version = str(winreg.QueryValueEx(sub, "DisplayVersion")[0])
                    except OSError:
                        version = ""
                    out.append({"name": name, "version": version})
    out.sort(key=lambda p: p["name"].lower())
    return out


def _desktop_shortcuts() -> list[str]:
    desktop = Path.home() / "Desktop"
    names = [p.stem for p in desktop.glob("*.lnk")]
    pub = Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if pub.is_dir():
        names.extend(p.stem for p in pub.rglob("*.lnk"))
    return sorted({n for n in names if n})


def _matches(haystack: str, needle: str) -> bool:
    # containment check kept in a helper — plain string comparison, no SQL
    return needle in haystack


# winget runs via create_subprocess_exec (argv list, no shell); deny-list is defense in depth.
_APP_FORBIDDEN_CHARS = "\"`$;|&<>"


def _normalize_app(args: dict[str, Any]) -> str | None:
    """The ``app`` argument as a stripped string, or ``None`` if not a string.

    Both the pre-execution check and ``execute()`` read the app name through
    this one helper so a non-string ``app`` is rejected the same way everywhere.
    """
    app = args.get("app")
    if not isinstance(app, str):
        return None
    # Full-width (U+3000) and no-break (U+00A0) spaces are ordinary in CJK
    # display names, but isprintable() treats both as invisible — turn them
    # into plain spaces before stripping.
    return app.replace("\u3000", " ").replace("\xa0", " ").strip()


def _software_install_check_fn(args: dict[str, Any]) -> tuple[bool, str]:
    """Pre-execution safety check for software.install.

    Deny-list style: reject only a non-string name, the empty name, runaway
    length, option-like leading dashes, control/invisible characters, and
    shell/quote metacharacters — everything a real winget display name may
    contain (plus signs, brackets, commas, ...) passes. The approval prompt
    binds to this display name, so keep it inert.
    """
    app = _normalize_app(args)
    if app is None:
        return False, "app must be a string"
    if not app:
        return False, "app is required"
    if len(app) > 200:
        return False, "app is too long (max 200 characters)"
    if app.startswith("-"):
        return False, "app must not start with '-'"
    if not app.isprintable():
        return False, "app must not contain control or invisible characters"
    if any(ch in _APP_FORBIDDEN_CHARS for ch in app):
        return False, 'app contains forbidden characters (" ` $ ; | & < >)'
    return True, ""


@tool_registry.register(
    category="system",
    risk_level="low",
    emoji="💾",
    params_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Optional name filter — list matching software only",
            },
        },
    },
)
class SoftwareListTool(ToolBase):
    """List installed software (registry + shortcuts); answer '有没有装 X'."""

    name = "software.list"
    description = (
        "List software installed on this computer (from registry and "
        "shortcuts). Use to check whether something is installed, or find "
        "what's available. Optional 'query' filters by name substring."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        try:
            programs = await asyncio.to_thread(_registry_programs)
            shortcuts = await asyncio.to_thread(_desktop_shortcuts)
        except Exception as e:
            return ToolResult(success=False, error=f"scan failed: {e}")

        query = str(args.get("query", "")).strip().lower()
        if query:
            programs = [p for p in programs if _matches(p["name"].lower(), query)]
            shortcuts = [s for s in shortcuts if _matches(s.lower(), query)]

        lines = [f"Installed software ({len(programs)} matched):"]
        for p in programs[:60]:
            ver = f" v{p['version']}" if p["version"] else ""
            lines.append(f"- {p['name']}{ver}")
        if query and shortcuts:
            lines.append(f"Related shortcuts: {', '.join(shortcuts[:20])}")
        elif not query and shortcuts:
            lines.append(f"(+ {len(shortcuts)} start-menu/desktop shortcuts)")
        if not programs:
            lines.append("(no matching installed software found)")
        return ToolResult(success=True, output="\n".join(lines))


@tool_registry.register(
    category="system",
    risk_level="high",
    emoji="📦",
    check_fn=_software_install_check_fn,
    params_schema={
        "type": "object",
        "required": ["app"],
        "properties": {
            "app": {
                "type": "string",
                "description": "App name or winget id to install (e.g. 'QQ' or 'Tencent.QQ')",
            },
        },
    },
)
class SoftwareInstallTool(ToolBase):
    """Install software via winget (search resolves name → id first)."""

    name = "software.install"
    description = (
        "Install software on this computer using winget. Resolves the app "
        "name to a winget id via search, then installs silently. Requires "
        "user approval every time. If the install needs elevation (UAC), "
        "the result says so — the user must finish it manually."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        app = _normalize_app(args)
        if app is None:
            return ToolResult(success=False, error="app must be a string")
        if not app:
            return ToolResult(success=False, error="app is required")

        # already installed?
        try:
            installed = await asyncio.to_thread(_registry_programs)
            if any(_matches(p["name"].lower(), app.lower()) for p in installed):
                return ToolResult(
                    success=True,
                    output=f"'{app}' appears to already be installed — nothing to do.",
                )
        except Exception:
            pass

        async def run(cmd: list[str], timeout: float) -> tuple[int, str]:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except TimeoutError:
                proc.kill()
                await proc.wait()  # S4: reap zombie before returning
                return 124, "timeout"
            return proc.returncode or 0, out.decode("utf-8", errors="replace")[-2000:]

        # resolve display name -> winget id via search
        winget_id = app
        code, out = await run(
            ["winget", "search", "--name", app, "--accept-source-agreements"],
            timeout=60,
        )
        for line in out.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("-", "Name", "版本", "---")):
                continue
            if _matches(stripped.lower(), app.lower()):
                parts = stripped.split()
                winget_id = parts[0]
                break

        code, out = await run(
            [
                "winget", "install", "--id", winget_id, "-e", "--silent",
                "--accept-source-agreements", "--accept-package-agreements",
            ],
            timeout=600,
        )
        low = out.lower()
        if code == 0 and ("successfully installed" in low or "已成功安装" in out):
            return ToolResult(success=True, output=f"Installed '{app}' (winget id {winget_id}).")
        if "administrator" in low or "elevat" in low or "提升" in out or "管理员" in out:
            return ToolResult(
                success=False,
                error=(
                    f"Installing '{app}' requires administrator elevation — "
                    "the user must run it manually (needs_attention)."
                ),
            )
        return ToolResult(
            success=False,
            error=f"winget install failed (exit {code}): {out[-400:]}",
        )

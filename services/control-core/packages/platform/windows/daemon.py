"""Windows Daemon — logon autostart for the SuperSelf Agent (C2).

Adapted from OpenClaw's src/daemon/schtasks-*.ts intent (always-on
assistant) with a simpler per-user mechanism: the HKCU Run registry key
needs no administrator and starts the app at every logon.

The packaged desktop app autostarts its own EXE; in web-test mode the
venv python + start_web.py command is used. Actual installation is a
user decision — routes only expose the capability.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "SuperSelfAgent"


def _default_command() -> str:
    """Best-effort default: packaged sidecar/desktop exe, else web-test."""
    exe_dir = None
    try:
        exe = Path(os.environ.get("ZCODE_APP_EXE", ""))
        if exe.is_file():
            exe_dir = exe.parent
    except Exception:
        pass
    if exe_dir is None:
        # look next to the repo for the packaged app layout
        for candidate in (Path.home() / "AppData" / "Local" / "Zcode Desktop Agent"):
            if (candidate / "Zcode Desktop Agent.exe").is_file():
                exe_dir = candidate
                break
    if exe_dir is not None:
        exe = exe_dir / "Zcode Desktop Agent.exe"
        if exe.is_file():
            return f'"{exe}"'
    # web-test fallback: venv python + start_web.py
    web_test = Path(__file__).resolve().parents[3] / "web-test" / "start_web.py"
    venv_py = Path(__file__).resolve().parents[2] / ".venv-win" / "Scripts" / "python.exe"
    if web_test.is_file() and venv_py.is_file():
        return f'"{venv_py}" "{web_test}"'
    return ""


def daemon_status() -> dict[str, object]:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, vtype = winreg.QueryValueEx(key, _VALUE_NAME)
            return {"installed": True, "command": value, "mechanism": "HKCU Run"}
    except OSError:
        return {"installed": False, "command": None, "mechanism": "HKCU Run"}


def install_daemon(command: str | None = None) -> dict[str, object]:
    import winreg

    cmd = (command or "").strip() or _default_command()
    if not cmd:
        raise ValueError(
            "no autostart command found — pass one explicitly "
            "(packaged app not detected and web-test layout missing)"
        )
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, cmd)
    return daemon_status()


def remove_daemon() -> dict[str, object]:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _VALUE_NAME)
    except FileNotFoundError:
        pass
    return daemon_status()


def is_app_running() -> bool:
    """Best-effort check that the web-test server is listening."""
    try:
        import socket

        with socket.create_connection(("127.0.0.1", 8765), timeout=1):
            return True
    except OSError:
        return False


def restart_if_dead() -> bool:
    """Watchdog hook: if the server is down, (re)start it hidden.
    Returns True when a start was attempted.

    S11 fix: the old code did cmd.strip('"') on a string like
    '"python.exe" "start_web.py"' which produced garbage — now we parse
    the command into an argv list with shlex and run shell=False.
    """
    import shlex

    if is_app_running():
        return False
    cmd = _default_command()
    if not cmd:
        return False
    try:
        argv = [a.strip('"') for a in shlex.split(cmd, posix=False)]
        subprocess.Popen(
            argv,
            shell=False,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return True
    except Exception:
        return False

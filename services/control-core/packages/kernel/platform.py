"""Cross-platform utilities — single source of truth for OS differences.

Supports Windows, Linux, and macOS. All kernel modules use these helpers
instead of direct OS calls, ensuring portable behavior.

References:
- Codex: exec_policy.rs (platform-specific execution policies)
- Hermes: terminal backends (local, Docker, SSH, Modal, etc.)
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CommandResult:
    """Result from a cross-platform command execution."""
    exit_code: int
    stdout: str
    stderr: str
    command: list[str] = field(default_factory=list)


class Platform:
    """Cross-platform detection and utilities."""

    # ── Detection ─────────────────────────────────────────────────

    @staticmethod
    def is_windows() -> bool:
        return sys.platform == "win32"

    @staticmethod
    def is_linux() -> bool:
        return sys.platform.startswith("linux")

    @staticmethod
    def is_macos() -> bool:
        return sys.platform == "darwin"

    @staticmethod
    def name() -> str:
        """Return platform name: 'windows' | 'linux' | 'macos' | 'unknown'."""
        if Platform.is_windows():
            return "windows"
        elif Platform.is_linux():
            return "linux"
        elif Platform.is_macos():
            return "macos"
        return "unknown"

    @staticmethod
    def supported() -> list[str]:
        """List of supported platform identifiers."""
        return ["windows", "linux", "macos"]

    # ── Paths ──────────────────────────────────────────────────────

    @staticmethod
    def home_dir() -> Path:
        """User home directory."""
        return Path.home()

    @staticmethod
    def desktop_dir() -> Path:
        """User desktop directory (cross-platform)."""
        if Platform.is_linux():
            xdg = os.environ.get("XDG_DESKTOP_DIR")
            if xdg:
                return Path(xdg)
        return Path.home() / "Desktop"

    @staticmethod
    def documents_dir() -> Path:
        """User documents directory (cross-platform)."""
        if Platform.is_windows():
            return Path.home() / "Documents"
        elif Platform.is_linux():
            xdg = os.environ.get("XDG_DOCUMENTS_DIR")
            if xdg:
                return Path(xdg)
        return Path.home() / "Documents"

    @staticmethod
    def downloads_dir() -> Path:
        """User downloads directory (cross-platform)."""
        if Platform.is_linux():
            xdg = os.environ.get("XDG_DOWNLOAD_DIR")
            if xdg:
                return Path(xdg)
        return Path.home() / "Downloads"

    @staticmethod
    def config_dir(app_name: str = "zcode") -> Path:
        """Application config directory (platform-specific)."""
        if Platform.is_windows():
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif Platform.is_macos():
            base = Path.home() / "Library" / "Application Support"
        else:  # Linux/FreeBSD
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return base / app_name

    @staticmethod
    def data_dir(app_name: str = "zcode") -> Path:
        """Application data directory (platform-specific)."""
        if Platform.is_windows():
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif Platform.is_macos():
            base = Path.home() / "Library" / "Application Support"
        else:  # Linux/FreeBSD
            base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        return base / app_name

    @staticmethod
    def cache_dir(app_name: str = "zcode") -> Path:
        """Application cache directory (platform-specific)."""
        if Platform.is_windows():
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif Platform.is_macos():
            base = Path.home() / "Library" / "Caches"
        else:
            base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        return base / app_name

    @staticmethod
    def temp_dir() -> Path:
        """System temporary directory."""
        import tempfile
        return Path(tempfile.gettempdir())

    @staticmethod
    def workspace_dir() -> Path:
        """Agent workspace directory."""
        data = Platform.data_dir()
        ws = data / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    @staticmethod
    def normalize_path(path: str | Path) -> Path:
        """Normalize a path for the current platform (handles forward/back slashes)."""
        p = Path(str(path).replace("\\", "/"))
        return p.resolve() if p.exists() else p.absolute()

    # ── Process Management ─────────────────────────────────────────

    @staticmethod
    async def run_command(
        cmd: list[str],
        timeout: int = 30,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        """Execute a command cross-platform (no shell=True).

        Uses asyncio.create_subprocess_exec which is safe on all platforms.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd) if cwd else None,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
            return CommandResult(
                exit_code=proc.returncode or 0,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
                command=cmd,
            )
        except asyncio.TimeoutError:
            return CommandResult(
                exit_code=-1,
                stdout="",
                stderr=f"Command timed out after {timeout}s",
                command=cmd,
            )
        except FileNotFoundError:
            return CommandResult(
                exit_code=-1,
                stdout="",
                stderr=f"Command not found: {cmd[0]}",
                command=cmd,
            )
        except Exception as e:
            return CommandResult(
                exit_code=-1,
                stdout="",
                stderr=str(e),
                command=cmd,
            )

    @staticmethod
    def shell_available() -> str:
        """Return the available shell path for the platform."""
        if Platform.is_windows():
            return "powershell.exe"
        else:
            return "/bin/bash"

    # ── File Operations ────────────────────────────────────────────

    @staticmethod
    def is_path_writable(path: str | Path) -> bool:
        """Check if a path is writable on the current platform."""
        p = Path(path)
        try:
            test_file = p / ".write_test"
            test_file.write_text("test", encoding="utf-8")
            test_file.unlink()
            return True
        except (PermissionError, OSError):
            return False

    @staticmethod
    def make_executable(path: str | Path) -> bool:
        """Make a file executable (chmod +x on Unix, no-op on Windows)."""
        if Platform.is_windows():
            return True  # Windows doesn't use exec bits
        try:
            import stat
            p = Path(path)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return True
        except (PermissionError, OSError):
            return False

    # ── Environment ────────────────────────────────────────────────

    @staticmethod
    def get_env(key: str, default: str = "") -> str:
        """Get environment variable (cross-platform)."""
        return os.environ.get(key, default)

    @staticmethod
    def set_env(key: str, value: str, persistent: bool = False) -> None:
        """Set environment variable.

        Args:
            persistent: If True, persists across sessions
                       (Windows: registry, Linux: ~/.bashrc append)
        """
        os.environ[key] = value
        if persistent:
            if Platform.is_windows():
                import subprocess
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-Command",
                     f"[Environment]::SetEnvironmentVariable('{key}', '{value}', 'User')"],
                    capture_output=True, timeout=10,
                )
            else:
                bashrc = Path.home() / ".bashrc"
                with open(bashrc, "a") as f:
                    f.write(f'\nexport {key}="{value}"')

    # ── System Info ────────────────────────────────────────────────

    @staticmethod
    def system_info() -> dict:
        """Get system information for diagnostics."""
        import platform as plat
        return {
            "os": Platform.name(),
            "os_version": plat.version(),
            "python_version": plat.python_version(),
            "machine": plat.machine(),
            "processor": plat.processor(),
            "home_dir": str(Platform.home_dir()),
            "desktop_dir": str(Platform.desktop_dir()),
            "data_dir": str(Platform.data_dir()),
            "workspace_dir": str(Platform.workspace_dir()),
        }

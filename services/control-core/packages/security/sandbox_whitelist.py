"""Sandbox Whitelist — manages which paths the agent can write to.

All path validation is delegated to path_validator.py (pure functions).
This module handles only the settings I/O and path checking logic.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from packages.security.path_validator import validate_whitelist_path

logger = logging.getLogger(__name__)

_SUGGESTED_DIRS = ["Desktop", "Documents", "Downloads", "Pictures"]


class SandboxWhitelist:
    """Manages writable path whitelist for file operations."""

    def __init__(self, data_dir: str):
        self.data_dir = Path(data_dir).resolve()
        self.workspace = self.data_dir / "workspace"
        self.settings_path = self.data_dir / "settings.json"
        self._whitelist: list[Path] | None = None

    @property
    def whitelist(self) -> list[Path]:
        """Validated whitelist paths (lazy-loaded)."""
        if self._whitelist is None:
            self._whitelist = self._load()
        return self._whitelist

    def _load(self) -> list[Path]:
        """Load and validate whitelist entries from settings."""
        if not self.settings_path.exists():
            return []

        try:
            with open(self.settings_path, encoding="utf-8") as f:
                raw_entries = json.load(f).get("sandbox", {}).get("allowWrite", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load sandbox settings: %s", e)
            return []

        return [
            p for p in (validate_whitelist_path(str(r)) for r in raw_entries)
            if p is not None
        ]

    def save(self, raw_paths: list[str]) -> dict:
        """Validate and persist whitelist entries."""
        saved: list[str] = []
        rejected: list[str] = []

        for raw in raw_paths:
            validated = validate_whitelist_path(str(raw))
            if validated is not None:
                saved.append(str(validated))
            else:
                rejected.append(str(raw))

        settings: dict = {}
        if self.settings_path.exists():
            try:
                with open(self.settings_path, encoding="utf-8") as f:
                    settings = json.load(f)
            except (json.JSONDecodeError, OSError):
                pass

        settings["sandbox"] = {"allowWrite": saved}
        self.settings_path.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._whitelist = None  # invalidate cache

        return {"saved": saved, "rejected": rejected}

    def is_allowed(self, path: str | Path, *, allow_temp: bool = True) -> bool:
        """Check if a target path is within allowed write zones.

        allow_temp=False removes the blanket system-temp allowance — used by
        bulk-read operations (doc.index) where scanning %TEMP% would harvest
        other applications' transient data; those paths then need an explicit
        whitelist entry.
        """
        target = Path(path).resolve()

        # Always allow: workspace, data dir, system temp
        if self._contains(self.workspace, target) or self._contains(self.data_dir, target):
            return True

        if allow_temp:
            import tempfile
            if self._contains(Path(tempfile.gettempdir()).resolve(), target):
                return True

        # Check user whitelist
        return any(self._contains(allowed, target) for allowed in self.whitelist)

    def check(self, path: str | Path, *, allow_temp: bool = True) -> tuple[bool, str]:
        """Check and return (allowed, human-readable reason)."""
        if self.is_allowed(path, allow_temp=allow_temp):
            return True, "在允许的目录内"

        target = Path(path).resolve()
        if not allow_temp:
            import tempfile
            tmp = Path(tempfile.gettempdir()).resolve()
            if self._contains(tmp, target):
                return False, "临时目录不会被自动索引：如需索引请将该目录显式加入白名单"

        target = Path(path).resolve()
        home = Path.home().resolve()

        if self._contains(home, target):
            try:
                rel = target.relative_to(home)
                return False, f"路径 {rel} 不在白名单中，可在设置中添加。"
            except ValueError:
                pass

        return False, f"路径 {target} 不在允许的写入范围内。"

    def status(self) -> dict:
        """Current sandbox status for the settings UI."""
        home = Path.home().resolve()
        suggested = []
        for name in _SUGGESTED_DIRS:
            full = home / name
            if full.exists():
                suggested.append({
                    "name": name,
                    "path": str(full),
                    "allowed": any(self._contains(w, full) for w in self.whitelist),
                })
        return {
            "whitelist": [str(p) for p in self.whitelist],
            "workspace": str(self.workspace),
            "suggested": suggested,
        }

    @staticmethod
    def _contains(parent: Path, child: Path) -> bool:
        """True if child is inside parent (or equals it)."""
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

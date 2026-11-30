"""Path validation utilities for sandbox whitelist.

Pure functions — no file I/O. Separated from whitelist I/O for clarity.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path, PureWindowsPath

logger = logging.getLogger(__name__)

_TRAVERSAL_PATTERN = re.compile(r"\.\.[\\/]")
_SYSTEM_DIRS = frozenset({
    "windows", "program files", "program files (x86)",
    "programdata", "$recycle.bin", "system volume information",
})


def validate_whitelist_path(raw: str) -> Path | None:
    """Validate a user-supplied whitelist path.

    Returns a resolved absolute Path if safe, None otherwise.

    Rejects:
    - Empty or whitespace-only strings
    - Paths containing ../ traversal sequences
    - Relative paths (must be absolute)
    - Root drives (C:\\, D:\\ — too broad)
    - System directories (Windows, Program Files, etc.)
    """
    if not raw or not raw.strip():
        return None

    stripped = raw.strip()

    if _TRAVERSAL_PATTERN.search(stripped):
        logger.warning("Rejected whitelist path with traversal: %r", stripped)
        return None

    pure = PureWindowsPath(stripped)
    if not pure.is_absolute():
        logger.warning("Rejected relative whitelist path: %r", stripped)
        return None

    try:
        resolved = Path(stripped).resolve()
    except (OSError, ValueError) as e:
        logger.warning("Failed to resolve whitelist path %r: %s", stripped, e)
        return None

    if _is_system_dir(resolved):
        logger.warning("Rejected system directory: %r", stripped)
        return None

    if _is_root_drive(resolved):
        logger.warning("Rejected root drive: %r", stripped)
        return None

    return resolved


def _is_system_dir(path: Path) -> bool:
    """Check if the path is inside a system directory."""
    for part in path.parts:
        if part.lower() in _SYSTEM_DIRS:
            return True
    return False


def _is_root_drive(path: Path) -> bool:
    """Check if the path is a root drive (e.g., C:\\ or D:\\)."""
    if not path.drive:
        return False
    # Root drive has exactly: drive + separator (2 parts)
    return len(path.parts) <= 2

"""Shared utilities for document generation (no user input handling)."""

from __future__ import annotations

import re
from pathlib import Path

_PATTERN = re.compile(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]")


def output_dir() -> Path:
    """Get workspace outputs directory."""
    import os

    data = os.environ.get("ZCODE_DATA_DIR", ".")
    out = Path(data) / "workspace" / "outputs"
    out.mkdir(parents=True, exist_ok=True)
    return out


def make_path(name: str, ext: str) -> Path:
    """Build output file path from a sanitized name."""
    cleaned = _PATTERN.sub("_", name)[:50] or "output"
    return output_dir() / (cleaned + "." + ext)

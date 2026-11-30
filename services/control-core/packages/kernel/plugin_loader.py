"""Plugin Loader — self-extension with an approval gate (D5).

Pi extensions idea, Python-shaped: drop ``*.py`` files into
``<data>/plugins/``; each may register tools via the standard
``@tool_registry.register`` decorator. Nothing loads until the user
approves it via the API — unapproved plugins stay inert files.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data)


def _plugins_dir() -> Path:
    p = _data_dir() / "plugins"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _config_path() -> Path:
    return _data_dir() / "plugins.json"


def _load_config() -> dict[str, Any]:
    try:
        return json.loads(_config_path().read_text(encoding="utf-8"))
    except Exception:
        return {"approved": [], "loaded": []}


def _save_config(cfg: dict[str, Any]) -> None:
    _config_path().write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def scan_plugins() -> list[dict[str, Any]]:
    """All plugin files on disk with approval/load state."""
    cfg = _load_config()
    out = []
    for p in sorted(_plugins_dir().glob("*.py")):
        if p.name.startswith("_"):
            continue
        out.append({
            "name": p.stem,
            "approved": p.stem in cfg.get("approved", []),
            "loaded": p.stem in cfg.get("loaded", []),
        })
    return out


def approve(name: str, approved: bool = True) -> dict[str, Any]:
    cfg = _load_config()
    lst = cfg.setdefault("approved", [])
    if approved and name not in lst:
        lst.append(name)
    if not approved and name in lst:
        lst.remove(name)
        # disabling also forgets it was loaded
        cfg["loaded"] = [n for n in cfg.get("loaded", []) if n != name]
    _save_config(cfg)
    return {"name": name, "approved": approved}


def load_approved() -> list[str]:
    """Import every approved-and-not-yet-loaded plugin (idempotent)."""
    from packages.policy.unified_registry import tool_registry

    before = len(tool_registry.list_tools(edition=None))
    cfg = _load_config()
    loaded = cfg.setdefault("loaded", [])
    newly = []
    for name in cfg.get("approved", []):
        if name in loaded:
            continue
        path = _plugins_dir() / f"{name}.py"
        if not path.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"user_plugin_{name}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # noqa: S307 — user-approved file
            try:
                from packages.kernel.plugin_hooks import register_module_hooks

                register_module_hooks(mod)  # F2-1: collect hook functions
            except Exception:
                pass
            loaded.append(name)
            newly.append(name)
        except Exception as e:
            logger.warning("plugin '%s' failed to load: %s", name, e)
    _save_config(cfg)
    if newly:
        logger.info(
            "plugins loaded: %s (+%d tools)", newly,
            len(tool_registry.list_tools(edition=None)) - before,
        )
    return newly

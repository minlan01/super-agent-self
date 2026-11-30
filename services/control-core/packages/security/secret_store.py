"""Secret Store — Windows Credential Manager via keyring (F2-4).

API slot keys / plugin secrets move out of plaintext JSON into the
system credential manager. Graceful fallback: when keyring is broken or
unavailable, secrets stay in a plaintext file (same as before) so the
system never locks the user out.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_SERVICE = "SuperSelfAgent"


def _fallback_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "secrets_fallback.json"


def _keyring_ok() -> bool:
    try:
        import keyring

        return keyring.get_keyring() is not None
    except Exception:
        return False


def set_secret(name: str, value: str) -> None:
    try:
        import keyring

        keyring.set_password(_SERVICE, name, value)
        return
    except Exception:
        logger.debug("keyring set failed, falling back to file", exc_info=True)
    try:
        data = {}
        p = _fallback_path()
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
        data[name] = value
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        logger.warning("secret store failed for %s", name)


def get_secret(name: str) -> str | None:
    try:
        import keyring

        v = keyring.get_password(_SERVICE, name)
        if v is not None:
            return v
    except Exception:
        pass
    try:
        p = _fallback_path()
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8")).get(name)
    except Exception:
        pass
    return None


def delete_secret(name: str) -> None:
    try:
        import keyring

        keyring.delete_password(_SERVICE, name)
    except Exception:
        pass
    try:
        p = _fallback_path()
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            data.pop(name, None)
            p.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def backend_name() -> str:
    if _keyring_ok():
        try:
            import keyring

            return type(keyring.get_keyring()).__name__
        except Exception:
            pass
    return "file-fallback"

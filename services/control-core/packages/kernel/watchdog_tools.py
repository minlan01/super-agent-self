"""File Watcher + E-Stop sentinel (F2-3 + F2-9).

- WatchService: poll-based file watcher — the agent can ask to be told
  when a file/directory appears, changes, or disappears ("配置文件变了
  就告诉我"). One-shot per registration.
- estop: Hermes estop pattern — while <data>/ESTOP exists, the executor
  refuses to run further steps ("别再动了" panic switch).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── E-Stop ───────────────────────────────────────────────────────────


def _data_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data)


def estop_file() -> Path:
    return _data_dir() / "ESTOP"


def is_estopped() -> bool:
    return estop_file().is_file()


def set_estop(on: bool, reason: str = "") -> dict[str, Any]:
    p = estop_file()
    if on:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(reason or "estop", encoding="utf-8")
        logger.warning("E-STOP engaged")
    else:
        p.unlink(missing_ok=True)
        logger.info("E-STOP released")
    return estop_status()


def estop_status() -> dict[str, Any]:
    if not is_estopped():
        return {"active": False}
    try:
        reason = estop_file().read_text(encoding="utf-8").strip()[:200]
    except Exception:
        reason = ""
    return {"active": True, "reason": reason}


# ── File Watcher ─────────────────────────────────────────────────────

_VALID_EVENTS = ("changed", "created", "deleted")


class WatchService:
    """Poll-based file watcher; each registration fires once."""

    def __init__(self, poll_interval: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._watches: dict[str, dict[str, Any]] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.poll_interval = poll_interval

    def status(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"id": k, "path": w["path"], "events": w["events"]}
                for k, w in self._watches.items()
            ]

    def watch(self, watch_id: str, path: str, events: list[str]) -> dict[str, Any] | None:
        events = [e for e in events if e in _VALID_EVENTS]
        if not events:
            return None
        p = Path(path)
        with self._lock:
            self._watches[watch_id] = {
                "path": str(p),
                "events": events,
                "mtime": p.stat().st_mtime if p.exists() else None,
                "exists": p.exists(),
            }
        self.start()
        return {"id": watch_id, "path": str(p), "events": events}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="file-watcher")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval):
            try:
                self._poll_once()
            except Exception:
                logger.debug("file watcher poll failed", exc_info=True)

    def _poll_once(self) -> None:
        with self._lock:
            items = list(self._watches.items())
        for wid, w in items:
            p = Path(w["path"])
            now_exists = p.exists()
            now_mtime = p.stat().st_mtime if now_exists else None
            fired = None
            if w["exists"] and not now_exists and "deleted" in w["events"]:
                fired = "deleted"
            elif not w["exists"] and now_exists and "created" in w["events"]:
                fired = "created"
            elif (
                w["exists"]
                and now_exists
                and w["mtime"] is not None
                and now_mtime != w["mtime"]
                and "changed" in w["events"]
            ):
                fired = "changed"
            if fired:
                with self._lock:
                    self._watches.pop(wid, None)  # one-shot
                self._notify(w["path"], fired)

    @staticmethod
    def _notify(path: str, event: str) -> None:
        logger.info("file watch fired: %s %s", event, path)
        try:
            from packages.kernel.event_bus import Event, EventType, get_event_bus

            get_event_bus().emit(Event(
                type=EventType.FILE_CHANGED,
                session_id="default",
                data={"path": path, "event": event},
            ))
        except Exception:
            pass
        try:
            from packages.notification.notification_service import notification_service

            zh = {"changed": "发生了变化", "created": "已创建", "deleted": "已删除"}
            notification_service.create(
                user_id="default", ntype="info",
                title="文件监视",
                message=f"{path} {zh.get(event, event)}",
            )
        except Exception:
            pass


_service: WatchService | None = None
_w_lock = threading.Lock()


def get_watch_service() -> WatchService:
    global _service
    with _w_lock:
        if _service is None:
            _service = WatchService()
    return _service

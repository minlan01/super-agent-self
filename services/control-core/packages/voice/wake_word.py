"""Wake Word Service — pluggable voice activation.

Adapted from Hermes Agent's tools/wake_word.py (MIT license), scaled to our
architecture: the audio capture + keyword detection runs where the microphone
is — today that is the frontend (Web Speech API in the webview/browser), with
an optional server-side engine hook (openwakeword) for packaged deployments
that install it. The backend owns the phrase configuration and relays wake
events onto the kernel EventBus so every client reacts.
"""

from __future__ import annotations

import threading
from typing import Any

import structlog

logger = structlog.get_logger()

_DEFAULT_PHRASE = "小助手"
_MIN_PHRASE_LEN = 2
_MAX_PHRASE_LEN = 20


def detect_offline_engine() -> dict[str, Any]:
    """F1-8: probe optional offline wake-word engines (graceful degradation).

    openwakeword → best (pretrained models, CPU-friendly);
    neither installed → server engine unavailable, browser stays default.
    """
    engines: dict[str, Any] = {"openwakeword": False, "sounddevice": False}
    try:
        import openwakeword  # noqa: F401

        engines["openwakeword"] = True
    except ImportError:
        pass
    try:
        import sounddevice  # noqa: F401

        engines["sounddevice"] = True
    except ImportError:
        pass
    engines["available"] = engines["openwakeword"] and engines["sounddevice"]
    if not engines["available"]:
        engines["install_hint"] = (
            "pip install openwakeword sounddevice → 重启服务后 server 引擎可用"
        )
    return engines


class WakeWordService:
    def __init__(self) -> None:
        self._enabled = False
        self._phrase = _DEFAULT_PHRASE
        self._engine = "browser"  # detection engine: browser (default) | server
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "phrase": self._phrase,
                "engine": self._engine,
                "offline_engines": detect_offline_engine(),
            }

    def configure(self, *, enabled: bool | None = None, phrase: str | None = None) -> dict[str, Any]:
        with self._lock:
            if phrase is not None:
                p = phrase.strip()
                if not (_MIN_PHRASE_LEN <= len(p) <= _MAX_PHRASE_LEN):
                    raise ValueError(
                        f"phrase must be {_MIN_PHRASE_LEN}-{_MAX_PHRASE_LEN} characters"
                    )
                self._phrase = p
            if enabled is not None:
                self._enabled = bool(enabled)
            # build the snapshot here — status() re-acquires this lock
            return {
                "enabled": self._enabled,
                "phrase": self._phrase,
                "engine": self._engine,
            }

    def trigger(self, *, source: str = "browser", transcript: str = "", session_id: str = "") -> bool:
        """A wake was detected (client-side). Relay onto the kernel bus.

        Returns False when wake-word mode is disabled (caller may ignore).
        """
        with self._lock:
            if not self._enabled:
                return False
            phrase = self._phrase

        try:
            from packages.kernel.event_bus import Event, EventType, get_event_bus

            get_event_bus().emit(Event(
                type=EventType.VOICE_WAKE,
                session_id=session_id,
                data={
                    "source": source,
                    "phrase": phrase,
                    "transcript": transcript[:200],
                },
            ))
        except Exception:
            logger.exception("Failed to emit voice.wake event")
        logger.info("Wake word triggered (source=%s, transcript=%r)", source, transcript[:50])
        return True


wake_word_service = WakeWordService()

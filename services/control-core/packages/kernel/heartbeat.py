"""Heartbeat Service — the agent's autonomous idle pulse (C1).

Adapted from OpenClaw heartbeat-runner + BaiLongma ticker with the
anti-harassment contract as a first-class citizen:

- A background thread wakes on a configurable interval and runs a
  DETERMINISTIC check (no LLM cost by default): aging pending approvals,
  failed cron jobs, stalled in-progress todos.
- Findings become a system notification — but at most once per
  ``min_notify_gap`` minutes (silent otherwise).
- OpenClaw-style silent token: "nothing to say" costs nothing and
  notifies nobody.

LLM-driven heartbeat turns (agent self-direction) are a future flag;
v1 keeps the pulse free.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_MIN = 30
MIN_NOTIFY_GAP_MIN = 60

_STATE_KEYS = ("enabled", "interval_min", "last_notify_ts")


def _state_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "heartbeat.json"


class HeartbeatService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state: dict[str, Any] = self._load()

    # ── state ───────────────────────────────────────────────────────

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(_state_path().read_text(encoding="utf-8"))
            return {
                "enabled": bool(data.get("enabled", True)),
                "interval_min": int(data.get("interval_min", DEFAULT_INTERVAL_MIN)),
                "last_notify_ts": float(data.get("last_notify_ts", 0)),
                # F1-5 LLM self-directed heartbeat (default off — costs tokens)
                "llm_mode": bool(data.get("llm_mode", False)),
                "tick_ttl": int(data.get("tick_ttl", 0)),  # self-adjusted interval, decrements each beat
                "base_interval_min": int(data.get("base_interval_min", DEFAULT_INTERVAL_MIN)),
            }
        except Exception:
            # A corrupt state file (bad JSON *or* wrong value types) must
            # never keep the app from starting — fall back to defaults.
            logger.warning("heartbeat state file corrupt, using defaults", exc_info=True)
            return {
                "enabled": True,
                "interval_min": DEFAULT_INTERVAL_MIN,
                "last_notify_ts": 0,
                "llm_mode": False,
                "tick_ttl": 0,
                "base_interval_min": DEFAULT_INTERVAL_MIN,
            }

    def _save(self) -> None:
        try:
            p = _state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self._state), encoding="utf-8")
        except Exception:
            logger.debug("heartbeat state save failed", exc_info=True)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._state,
                "running": self._thread is not None and self._thread.is_alive(),
            }

    def configure(
        self,
        *,
        enabled: bool | None = None,
        interval_min: int | None = None,
        llm_mode: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if enabled is not None:
                self._state["enabled"] = bool(enabled)
            if interval_min is not None:
                self._state["interval_min"] = max(1, int(interval_min))
                self._state["base_interval_min"] = self._state["interval_min"]
            if llm_mode is not None:
                self._state["llm_mode"] = bool(llm_mode)
            self._save()
            st = dict(self._state)
        if st["enabled"]:
            self.start()
        else:
            self.stop()  # disabling must also stop the thread
        return self.status()

    def set_tick_interval(self, seconds: int, ttl: int = 5) -> bool:
        """F1-5: the LLM heartbeat self-adjusts the pulse. The new interval
        lives for `ttl` beats, then reverts to base (BaiLongma ticker)."""
        try:
            minutes = max(1, min(int(seconds) // 60, 24 * 60))
            with self._lock:
                self._state["interval_min"] = minutes
                self._state["tick_ttl"] = max(1, min(int(ttl), 20))
                self._save()
            logger.info("heartbeat tick adjusted to %dmin (ttl %d)", minutes, ttl)
            return True
        except Exception:
            return False

    def _tick_ttl_decay(self) -> None:
        """After a self-adjusted interval expires, revert to base."""
        ttl = self._state.get("tick_ttl", 0)
        if ttl > 0:
            ttl -= 1
            with self._lock:
                self._state["tick_ttl"] = ttl
                if ttl == 0:
                    self._state["interval_min"] = self._state.get(
                        "base_interval_min", DEFAULT_INTERVAL_MIN
                    )
                self._save()

    def _llm_directed_brief(self, findings: list[str]) -> tuple[str, int] | None:
        """F1-5: let the LLM compose the notification from findings and
        optionally pick a tick interval. Returns (text, tick_seconds|0).

        S15 v2 fix: uses a DIRECT httpx call to the LLM API instead of
        the shared provider router — the router's cached httpx.AsyncClient
        is bound to the main event loop and cannot be reused from a
        background thread's loop. This creates a completely independent
        client+loop, eliminating all cross-loop contamination risk."""
        try:
            import os

            api_key = os.environ.get("DEEPSEEK_API_KEY", "")
            if not api_key:
                return None, 0

            import json as _json

            facts = "\n".join(f"- {f}" for f in findings) or "- (nothing pending)"
            sys_prompt = (
                "You are a personal assistant's heartbeat. Compose a short "
                "(<=80 chars) friendly Chinese notification from the facts. "
                "Then optionally output a JSON line to set your next check "
                "interval (60-86400s, 0=default). "
                'Output format: <text>{"tick": N}'
            )

            def _call_llm():
                """Fresh loop + fresh httpx client — zero shared state."""
                import asyncio as _a
                import httpx as _hx

                async def _gen():
                    async with _hx.AsyncClient(timeout=30) as client:
                        resp = await client.post(
                            "https://api.deepseek.com/v1/chat/completions",
                            headers={"Authorization": f"Bearer {api_key}"},
                            json={
                                "model": "deepseek-chat",
                                "messages": [
                                    {"role": "system", "content": sys_prompt},
                                    {"role": "user", "content": facts},
                                ],
                                "max_tokens": 200,
                            },
                        )
                        resp.raise_for_status()
                        data = resp.json()
                        return data.get("choices", [{}])[0].get("message", {}).get("content", "")

                return _a.run(_gen())

            import concurrent.futures as _cf

            with _cf.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(_call_llm)
                text = future.result(timeout=45)

            import re as _re

            text = (text or "").strip()
            tick = 0
            m = _re.search(r'\{"tick":\s*(\d+)\}', text)
            if m:
                tick = int(m.group(1))
                text = text[: m.start()].strip()
            return (text[:200] or None), tick
        except Exception:
            logger.debug("LLM heartbeat failed, falling back deterministic", exc_info=True)
            return None, 0

    # ── lifecycle ───────────────────────────────────────────────────

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            # Fresh Event per start: an in-flight stop() can only signal the
            # thread it captured, never resurrect a later-started one.
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(self._stop,), daemon=True, name="agent-heartbeat"
            )
            self._thread.start()
        logger.info("Heartbeat started (interval=%dmin)", self._state["interval_min"])

    def stop(self) -> None:
        """Stop the heartbeat thread (idempotent; used at app shutdown).

        The daemon thread wakes from its interval wait as soon as its stop
        event is set; join briefly and give up on timeout — a daemon thread
        dies with the process anyway.  ``self._thread`` is only cleared when
        it is still the thread we stopped, so a concurrent ``start()`` is
        never clobbered."""
        with self._lock:
            thread = self._thread
            stop_event = self._stop
        if thread is not None and thread.is_alive():
            stop_event.set()
            thread.join(timeout=5)
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def _run(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(self._wait_seconds()):
            try:
                if self._state.get("enabled"):
                    self.beat()
            except Exception:
                logger.debug("heartbeat beat failed", exc_info=True)

    def _wait_seconds(self) -> float:
        return max(60, self._state.get("interval_min", DEFAULT_INTERVAL_MIN) * 60)

    # ── the beat ────────────────────────────────────────────────────

    def _findings(self) -> list[str]:
        """Deterministic idle checks — no LLM, no cost."""
        out: list[str] = []
        try:
            from packages.cron.jobs import JobStore

            for job in JobStore().list_jobs():
                if job.auto_disabled:
                    out.append(f"定时任务「{job.name}」此前连续失败已自动停用，待你检查")
                    break
        except Exception:
            pass
        try:
            from packages.executor.tools.todo_tool import _get_store

            active = [
                i for i in _get_store("default").read()
                if i.get("status") == "in_progress"
            ]
            if active:
                out.append(f"待办中有 {len(active)} 项进行中：{'；'.join(i['content'][:30] for i in active[:3])}")
        except Exception:
            pass
        # E6 recovery slice: tasks whose rollout log never reached a
        # terminal event — likely killed by a crash/restart.
        try:
            from packages.kernel.rollout import find_interrupted

            for info in find_interrupted()[:3]:
                out.append(
                    f"任务 {info['task_id'][:8]}… 疑似中断（最后事件 {info['last_event']}，"
                    f"{info['events']} 条记录未收尾）"
                )
        except Exception:
            pass
        # N1: stalled task detection (agent_tianshu 4-stage pattern)
        try:
            from packages.kernel.stalled_recovery import LOOP_WINDOW, _get_stalled_tasks

            stalled = _get_stalled_tasks()
            loops = [st for st in stalled if st.get("loop")]
            regular = [st for st in stalled if not st.get("loop")]
            # loop items speak their own text — the "{elapsed}s 无进展 /
            # 即将重试" copy is false for them (their steps keep moving) —
            # and get one reserved slot so the 3-line cut cannot starve
            # them behind elapsed-only entries.
            picked = loops[:1]
            for st in regular:
                if len(picked) >= 3:
                    break
                picked.append(st)
            for st in loops[1:]:
                if len(picked) >= 3:
                    break
                picked.append(st)
            for st in picked:
                if st.get("loop"):
                    out.append(
                        f"任务 {st['task_id'][:8]}… 疑似陷入循环"
                        f"（最近 {LOOP_WINDOW} 步仅 {st['unique_actions']} 种动作）"
                    )
                else:
                    stage_labels = {1: "即将重试", 2: "停滞告警", 3: "即将回滚", 4: "自动回滚"}
                    out.append(
                        f"任务 {st['task_id'][:8]}… {stage_labels.get(st['stage'], '?')}"
                        f"（{st['elapsed_s']}s 无进展，阶段 {st['stage']}/4）"
                    )
        except Exception:
            pass
        return out

    def beat(self, *, force: bool = False) -> dict[str, Any]:
        """One pulse. Returns what happened (for the API / tests)."""
        # F3-4 daily briefing: once per day after 08:00 local time
        brief = self._daily_brief()

        findings = self._findings()
        if not findings and not brief:
            return {"silent": True, "notified": False, "findings": []}

        now = time.time()
        messages: list[str] = []
        if brief:
            messages.append(brief)
        if findings:
            messages.append("\n".join(f"- {f}" for f in findings))
        message = "\n\n".join(messages)

        # F1-5: LLM self-directed mode — model composes the text and may
        # adjust the tick; TTL decays each beat back to the base interval.
        tick_adjusted = 0
        if self._state.get("llm_mode") and findings:
            llm_text, tick = self._llm_directed_brief(findings)
            if llm_text:
                message = llm_text
            if tick:
                self.set_tick_interval(tick)
                tick_adjusted = tick
        self._tick_ttl_decay()

        gap_ok = now - self._state.get("last_notify_ts", 0) >= MIN_NOTIFY_GAP_MIN * 60
        if not force and not gap_ok and not brief:
            return {"silent": True, "notified": False, "findings": findings,
                    "reason": "anti-harassment: notified recently"}

        self._notify(message)
        if brief:
            self._emit_brief_card(brief)
        with self._lock:
            self._state["last_notify_ts"] = now
            self._save()
        return {"silent": False, "notified": True, "findings": findings,
                **({"brief": brief} if brief else {}),
                **({"tick_adjusted": tick_adjusted} if tick_adjusted else {})}

    def _daily_brief(self) -> str | None:
        """Once-per-day morning briefing (todos / disabled jobs / interrupted)."""
        today = time.strftime("%Y-%m-%d")
        if self._state.get("last_brief_date") == today:
            return None
        if time.localtime().tm_hour < 8:
            return None
        with self._lock:
            self._state["last_brief_date"] = today
            self._save()
        findings = self._findings()
        parts = [f"· {f}" for f in findings] or ["· 一切正常：无停用任务、无中断任务、待办无滞留项"]
        return "☀️ 今日简报\n" + "\n".join(parts)

    @staticmethod
    def _emit_brief_card(brief: str) -> None:
        try:
            from packages.kernel.event_bus import Event, EventType, get_event_bus

            get_event_bus().emit(Event(
                type=EventType.UI_CARD,
                session_id="default",
                data={"kind": "info", "title": "今日简报", "text": brief},
            ))
        except Exception:
            pass

    @staticmethod
    def _notify(message: str) -> None:
        try:
            from packages.notification.notification_service import notification_service

            notification_service.create(
                user_id="default", type="info",
                title="助手心跳巡检", message=message,
            )
        except Exception:
            logger.debug("heartbeat notification failed", exc_info=True)


_service: HeartbeatService | None = None
_svc_lock = threading.Lock()


def get_heartbeat_service() -> HeartbeatService:
    global _service
    with _svc_lock:
        if _service is None:
            _service = HeartbeatService()
    return _service

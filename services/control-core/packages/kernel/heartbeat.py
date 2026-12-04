"""Heartbeat Service — the agent's autonomous idle pulse (C1).

Adapted from OpenClaw heartbeat-runner + BaiLongma ticker with the
anti-harassment contract as a first-class citizen:

- A background thread wakes on a configurable interval and runs a
  DETERMINISTIC check (no LLM cost by default): aging pending approvals,
  failed cron jobs, stalled in-progress todos.
- A′9 delivery contract: findings are PRIVATE by default.  Only in
  ``llm_mode`` may the LLM turn them into a notification, and only if it
  decides they are worth interrupting the user for (empty text ==
  silence, no deterministic fallback).  Only findings not surfaced
  before reach the LLM, and three consecutive LLM outbounds without any
  user action mute further outbound until ``note_user_activity()``
  fires (the daily brief card keeps flowing).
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

_STATE_KEYS = (
    "enabled",
    "interval_min",
    "last_notify_ts",
    "last_user_ts",
    "unanswered_streak",
    "last_findings_ids",
)


def _state_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "heartbeat.json"


class HeartbeatService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # A′9-fix (W3): guards a whole beat — the heartbeat thread and a
        # concurrent force beat (system_config route) must not interleave
        # on _state; acquired non-blocking, a re-entrant call is told
        # "beat already in progress" instead of double-sending.
        self._beat_lock = threading.Lock()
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
                # A′9 contract: user activity, unanswered-LLM-outbound streak,
                # and which findings were already surfaced (dedup key set).
                "last_user_ts": float(data.get("last_user_ts", 0)),
                "unanswered_streak": int(data.get("unanswered_streak", 0)),
                "last_findings_ids": list(data.get("last_findings_ids", [])),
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
                "last_user_ts": 0,
                "unanswered_streak": 0,
                "last_findings_ids": [],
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

    def note_user_activity(self) -> None:
        """A′9: record a user action (chat message, notification read,
        approval vote, telegram reply) — resets the unanswered-LLM-outbound
        streak so the heartbeat may speak again."""
        with self._lock:
            self._state["last_user_ts"] = time.time()
            self._state["unanswered_streak"] = 0
            self._save()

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
                "(<=80 chars) Chinese message to the user only if something "
                "here is worth interrupting them for (a task that is stuck, "
                "failed, or needs their decision). If nothing is worth "
                "saying, output exactly "
                '{"tick": N} with no text (or just an empty line). '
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
            logger.debug("LLM heartbeat returned no text; staying silent", exc_info=True)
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

    def _findings_with_ids(self) -> list[tuple[str, str]]:
        """Deterministic idle checks — no LLM, no cost.  Returns
        ``(task_id, line)`` pairs so the delivery contract can tell which
        findings were already surfaced; entries without a natural task id
        use their own line as the id (content-derived, stable while the
        content is unchanged).  Detection logic and copy are unchanged."""
        out: list[tuple[str, str]] = []
        try:
            from packages.cron.jobs import JobStore

            for job in JobStore().list_jobs():
                if job.auto_disabled:
                    out.append((job.id, f"定时任务「{job.name}」此前连续失败已自动停用，待你检查"))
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
                line = f"待办中有 {len(active)} 项进行中：{'；'.join(i['content'][:30] for i in active[:3])}"
                out.append((line, line))
        except Exception:
            pass
        # E6 recovery slice: tasks whose rollout log never reached a
        # terminal event — likely killed by a crash/restart.
        try:
            from packages.kernel.rollout import find_interrupted

            for info in find_interrupted()[:3]:
                out.append((
                    info["task_id"],
                    f"任务 {info['task_id'][:8]}… 疑似中断（最后事件 {info['last_event']}，"
                    f"{info['events']} 条记录未收尾）",
                ))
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
                # A′9-fix (W2): qualify the id with the stage
                # (``task#stageN``) / loop marker (``task#loop``) so a
                # stage upgrade on the same task is a *new* finding and
                # gets re-surfaced.  Copy unchanged.
                if st.get("loop"):
                    out.append((
                        f"{st['task_id']}#loop",
                        f"任务 {st['task_id'][:8]}… 疑似陷入循环"
                        f"（最近 {LOOP_WINDOW} 步仅 {st['unique_actions']} 种动作）",
                    ))
                else:
                    stage_labels = {1: "即将重试", 2: "停滞告警", 3: "即将回滚", 4: "自动回滚"}
                    out.append((
                        f"{st['task_id']}#stage{st['stage']}",
                        f"任务 {st['task_id'][:8]}… {stage_labels.get(st['stage'], '?')}"
                        f"（{st['elapsed_s']}s 无进展，阶段 {st['stage']}/4）",
                    ))
        except Exception:
            pass
        return out

    def _findings(self) -> list[str]:
        """Lines-only view of :meth:`_findings_with_ids` (existing callers
        and tests keep the original ``list[str]`` signature)."""
        return [line for _, line in self._findings_with_ids()]

    def beat(self, *, force: bool = False) -> dict[str, Any]:
        """One pulse. Returns what happened (for the API / tests).

        A′9 delivery contract: findings go out only via the LLM (llm_mode,
        new findings only, LLM explicitly chose to speak); ``force``
        bypasses the 60-min notify gap but never the unanswered-stop mute;
        the daily brief card always flows, unaffected by gap or mute."""
        # A′9-fix (W3): one beat at a time — the heartbeat thread and a
        # concurrent force beat (system_config route) used to interleave
        # on _state (double notify, streak jumping by 2).  A re-entrant
        # call is refused instead of queueing a second send.
        if not self._beat_lock.acquire(blocking=False):
            return {"silent": True, "reason": "beat already in progress"}
        try:
            # F3-4 daily briefing: once per day after 08:00 local time
            brief = self._daily_brief()

            items = self._findings_with_ids()

            # A′9-fix (W3): snapshot state and decide under the lock; the
            # LLM call, notify and brief card run OUTSIDE the lock (never
            # hold a lock across a network call), then the outcome is
            # written back under the lock.
            with self._lock:
                now = time.time()
                ids = [tid for tid, _ in items]
                seen = set(self._state.get("last_findings_ids", []) or [])
                new_items = [(tid, line) for tid, line in items if tid not in seen]

                # Unanswered-stop: a user action after our last LLM outbound
                # resets the streak (in-memory here; persisted once in the
                # final save).
                if self._state.get("last_user_ts", 0) > self._state.get("last_llm_notify_ts", 0):
                    self._state["unanswered_streak"] = 0
                muted = self._state.get("unanswered_streak", 0) >= 3

                # F1-5: LLM self-directed mode — model composes the text (or
                # stays silent) and may adjust the tick; TTL decays each beat
                # back to the base interval.  The 60-min anti-harassment gap
                # paces LLM outbound only (the brief is exempt, as before).
                gap_ok = force or now - self._state.get("last_notify_ts", 0) >= MIN_NOTIFY_GAP_MIN * 60
                want_llm = bool(
                    self._state.get("llm_mode") and new_items and not muted and gap_ok
                )
                new_lines = [line for _, line in new_items]

            llm_text = None
            tick_adjusted = 0
            if want_llm:
                llm_text, tick = self._llm_directed_brief(new_lines)
                if tick:
                    self.set_tick_interval(tick)
                    tick_adjusted = tick
            self._tick_ttl_decay()

            send_llm = bool(llm_text)  # empty LLM text == silence; findings stay private otherwise
            if send_llm:
                self._notify(llm_text)
            if brief:
                self._emit_brief_card(brief)

            with self._lock:
                if send_llm:
                    self._state["unanswered_streak"] = self._state.get("unanswered_streak", 0) + 1
                    self._state["last_llm_notify_ts"] = now
                if send_llm or brief:
                    self._state["last_notify_ts"] = now
                # Mark ALL current findings as surfaced whether or not they
                # were sent — otherwise a mute window would dump every old
                # finding at once the moment it lifts.
                self._state["last_findings_ids"] = sorted(ids)
                self._save()
            return {
                "silent": not send_llm and not brief,
                "notified": send_llm,
                "findings": [line for _, line in items],
                **({"brief": brief} if brief else {}),
                **({"tick_adjusted": tick_adjusted} if tick_adjusted else {}),
                "muted": muted,
                "new_findings": len(new_items),
            }
        finally:
            self._beat_lock.release()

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

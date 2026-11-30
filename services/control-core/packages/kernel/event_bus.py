"""Event Bus — central pub/sub for all kernel events.

Inspired by Codex's event_mapping.rs and Pi's EventStream.
All kernel operations emit structured events; the frontend subscribes
via SSE for real-time updates (replacing 2-second polling).

Event flow:
    Kernel Operation → EventBus.emit(Event) → SSE → Frontend
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from enum import Enum
from typing import Any, AsyncIterator

import structlog

logger = structlog.get_logger(__name__)


class EventType(str, Enum):
    """All kernel event types."""

    # Turn lifecycle
    TURN_STARTED = "turn.started"
    TURN_PAUSED = "turn.paused"
    TURN_RESUMED = "turn.resumed"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_CANCELLED = "turn.cancelled"

    # LLM events
    LLM_TOKEN = "llm.token"             # Streaming token (real-time)
    LLM_INTENT = "llm.intent"           # Intent classification result
    LLM_THINKING = "llm.thinking"       # Thinking indicator
    LLM_COMPLETE = "llm.complete"       # Full response ready

    # Tool events
    TOOL_STARTED = "tool.started"
    TOOL_PROGRESS = "tool.progress"     # Progress update within a tool
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"

    # Approval events
    APPROVAL_NEEDED = "approval.needed"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_REJECTED = "approval.rejected"

    # Memory events
    MEMORY_UPDATED = "memory.updated"
    SKILL_MATCHED = "skill.matched"

    # System events
    SESSION_CREATED = "session.created"
    ERROR = "system.error"
    HEARTBEAT = "system.heartbeat"      # Keep-alive for SSE
    VOICE_WAKE = "voice.wake"           # Wake word detected (voice mode)
    WARNING = "system.warning"          # Non-fatal but user-visible condition
    STREAM_ERROR = "llm.stream_error"   # Stream interrupted (retrying/fallback)
    TOKEN_COUNT = "llm.token_count"     # Real token usage per request
    ITEM_STARTED = "item.started"       # Step-level lifecycle begin
    ITEM_COMPLETED = "item.completed"   # Step-level lifecycle end
    TASK_STEERED = "task.steered"       # User redirected a running task
    TASK_DIFF = "task.diff"             # Turn-level file change diff
    UI_CARD = "ui.card"                 # Declarative card for the chat (D7)
    FILE_CHANGED = "file.changed"       # Watched file created/changed/deleted


class Event:
    """A structured kernel event."""

    __slots__ = ("type", "session_id", "turn_id", "data", "timestamp", "seq")

    def __init__(
        self,
        type: EventType,
        session_id: str = "",
        turn_id: str | None = None,
        data: dict[str, Any] | None = None,
    ):
        self.type = type
        self.session_id = session_id
        self.turn_id = turn_id
        self.data = data or {}
        self.timestamp = datetime.now(UTC)
        self.seq = 0  # Set by EventBus

    def to_sse(self) -> str:
        """Format as SSE `data:` line."""
        payload = {
            "type": self.type.value,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "data": self.data,
            "timestamp": self.timestamp.isoformat(),
            "seq": self.seq,
        }
        return json.dumps(payload, ensure_ascii=False, default=str)

    def to_dict(self) -> dict:
        return {
            "type": self.type.value,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "data": self.data,
            "timestamp": self.timestamp.isoformat(),
            "seq": self.seq,
        }


class EventBus:
    """In-process pub/sub event bus with SSE support.

    Subscribers receive events filtered by session_id.
    Each subscriber gets its own asyncio.Queue, so slow consumers
    don't block fast ones.

    Usage:
        bus = EventBus()

        # Subscribe
        queue = bus.subscribe(session_id="abc")
        event = await queue.get()

        # Emit
        bus.emit(Event(EventType.TURN_STARTED, session_id="abc", data={...}))

        # Unsubscribe
        bus.unsubscribe(queue)
    """

    def __init__(self, max_queue_size: int = 256):
        self._subscribers: dict[str, list[asyncio.Queue[Event]]] = {}
        self._global_subscribers: list[asyncio.Queue[Event]] = []
        self._sequence = 0
        self._max_queue = max_queue_size
        self._event_history: list[Event] = []
        self._history_limit = 1000
        self._seq_lock = __import__("threading").Lock()  # N2: instance-level Lock
        self._main_loop: Any = None  # N-A1: captured for background-thread emit

    # ── Subscribe/Unsubscribe ────────────────────────────────────

    def subscribe(self, session_id: str) -> asyncio.Queue[Event]:
        """Subscribe to events for a specific session."""
        # N-A1: capture the running loop (subscribe is called from the
        # event loop) so background threads can use call_soon_threadsafe
        try:
            self._main_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._max_queue)
        if session_id not in self._subscribers:
            self._subscribers[session_id] = []
        self._subscribers[session_id].append(queue)
        logger.info("SSE subscriber added", session_id=session_id,
                     total=self.subscriber_count)
        return queue

    def subscribe_all(self) -> asyncio.Queue[Event]:
        """Subscribe to ALL events (for debugging/admin)."""
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._max_queue)
        self._global_subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Event]) -> None:
        """Remove a subscriber."""
        for sid, queues in self._subscribers.items():
            if queue in queues:
                queues.remove(queue)
                if not queues:
                    del self._subscribers[sid]
                break
        if queue in self._global_subscribers:
            self._global_subscribers.remove(queue)
        logger.info("SSE subscriber removed", total=self.subscriber_count)

    @property
    def subscriber_count(self) -> int:
        session_subs = sum(len(qs) for qs in self._subscribers.values())
        return session_subs + len(self._global_subscribers)

    # ── Emit ─────────────────────────────────────────────────────

    # S5: events that must never be dropped by queue overflow
    _CRITICAL_EVENT_TYPES = {
        EventType.APPROVAL_NEEDED, EventType.APPROVAL_GRANTED,
        EventType.APPROVAL_REJECTED, EventType.TURN_COMPLETED,
        EventType.TURN_FAILED, EventType.TURN_CANCELLED,
        EventType.WARNING, EventType.TASK_STEERED,
        EventType.UI_CARD, EventType.VOICE_WAKE,
    }

    def emit(self, event: Event) -> None:
        """Emit an event to all matching subscribers.

        S5: thread-safe — background threads (heartbeat/cron) call this
        directly; use call_soon_threadsafe for queue puts.
        """
        with self._seq_lock:
            self._sequence += 1
            event.seq = self._sequence

        # Store in history (S6: for late subscribers to catch up)
        self._event_history.append(event)
        if len(self._event_history) > self._history_limit:
            self._event_history = self._event_history[-self._history_limit:]

        # Deliver to session-specific subscribers
        queues = list(self._subscribers.get(event.session_id, []))
        for q in queues:
            self._safe_put(q, event)

        # Deliver to global subscribers
        for q in list(self._global_subscribers):
            self._safe_put(q, event)

        logger.debug(
            "Event emitted",
            type=event.type.value,
            session_id=event.session_id,
            seq=event.seq,
        )

    def _safe_put(self, queue: asyncio.Queue[Event], event: Event) -> None:
        """S5+S7: thread-safe put with priority-based overflow handling.

        N3 fix: check queue.full() and handle overflow IN THIS THREAD before
        deferring the put — call_soon_threadsafe defers exceptions to the
        loop thread where they escape our try/except.
        """
        is_critical = event.type in self._CRITICAL_EVENT_TYPES

        # N3: handle overflow in the current thread (not deferred)
        if queue.full():
            if not is_critical:
                return  # non-critical: drop silently
            # critical event: evict a non-critical from the queue NOW
            try:
                temp: list[Event] = []
                dropped = False
                while not dropped:
                    try:
                        old = queue.get_nowait()
                        if old.type not in self._CRITICAL_EVENT_TYPES:
                            dropped = True
                        else:
                            temp.append(old)
                    except asyncio.QueueEmpty:
                        break
                for item in temp:
                    queue.put_nowait(item)
                # space made — fall through to put below
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                return  # couldn't make room

        # now put (thread-safe via call_soon_threadsafe when loop is running)
        # N-A1 fix: in a background thread, get_event_loop() raises RuntimeError
        # and we'd fall through to an unsafe cross-thread put_nowait. Instead,
        # find the running loop via asyncio.get_running_loop (works from any
        # thread that has a running loop reference) or fall back to the loop
        # captured at bus creation time.
        try:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # background thread — no loop here; use the captured main loop
                loop = getattr(self, "_main_loop", None)
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(queue.put_nowait, event)
                return
        except RuntimeError:
            pass
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass  # race between full() check and put — rare, best effort

    def get_history_events(self, session_id: str, limit: int = 50) -> list[Event]:
        """S6: return recent Event objects for SSE replay (NOT dicts — the
        other get_history below returns dicts for API queries; this one
        must return Events so .to_sse() works in sse_stream)."""
        return [
            e for e in self._event_history
            if e.session_id == session_id
        ][-limit:]

    # ── SSE Stream ───────────────────────────────────────────────

    async def sse_stream(self, session_id: str) -> AsyncIterator[str]:
        """Generate SSE events for a session.

        S6: replays recent history before entering the live loop, so
        events emitted between HTTP connect and subscribe() aren't lost.
        """
        queue = self.subscribe(session_id)
        try:
            # Send initial connection event
            yield f"data: {json.dumps({'type': 'connected', 'session_id': session_id})}\n\n"

            # S6: replay recent history (up to 50 events)
            for event in self.get_history_events(session_id, limit=50):
                yield f"data: {event.to_sse()}\n\n"

            while True:
                try:
                    # Wait for event with timeout (for heartbeat)
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield f"data: {event.to_sse()}\n\n"
                except asyncio.TimeoutError:
                    # Send heartbeat to keep connection alive
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            self.unsubscribe(queue)

    # ── Query ────────────────────────────────────────────────────

    def get_history(self, session_id: str, limit: int = 50) -> list[dict]:
        """Get recent events for a session."""
        events = [
            e for e in self._event_history
            if e.session_id == session_id
        ]
        return [e.to_dict() for e in events[-limit:]]

    def get_stats(self) -> dict:
        return {
            "subscribers": self.subscriber_count,
            "sessions_with_subs": len(self._subscribers),
            "total_emitted": self._sequence,
            "history_size": len(self._event_history),
        }


# Convenience emitters — only the ones with actual callers remain.
# S18: emit_turn_started/emit_token/emit_tool_started/emit_tool_completed/
# emit_approval_needed/emit_turn_completed removed (zero callers, dead code).


def emit_warning(bus: EventBus, session_id: str, message: str, **extra: Any) -> None:
    """Non-fatal condition the user should see (failover, degradation...)."""
    bus.emit(Event(
        EventType.WARNING, session_id, None,
        {"message": message[:300], **extra},
    ))


def emit_stream_error(bus: EventBus, session_id: str, error: str, *, fallback: bool) -> None:
    """Stream broke mid-way; ``fallback`` says whether a retry is in progress."""
    bus.emit(Event(
        EventType.STREAM_ERROR, session_id, None,
        {"error": error[:300], "fallback": fallback},
    ))


def emit_token_count(bus: EventBus, session_id: str, usage: dict[str, int] | None, **extra: Any) -> None:
    """Real usage numbers per request (Codex TokenCount parity)."""
    bus.emit(Event(
        EventType.TOKEN_COUNT, session_id, None,
        {"usage": usage or {}, **extra},
    ))


def emit_item_started(bus: EventBus, session_id: str, item: str, **extra: Any) -> None:
    bus.emit(Event(EventType.ITEM_STARTED, session_id, None, {"item": item, **extra}))


def emit_item_completed(bus: EventBus, session_id: str, item: str, success: bool, **extra: Any) -> None:
    bus.emit(Event(
        EventType.ITEM_COMPLETED, session_id, None,
        {"item": item, "success": success, **extra},
    ))


# Singleton
_event_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    """Get or create the global EventBus instance."""
    global _event_bus
    if _event_bus is None:
        _event_bus = EventBus()
    return _event_bus

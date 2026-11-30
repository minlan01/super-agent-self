"""Turn System — conversation lifecycle management with pause/resume/cancel.

Inspired by Codex's session/turn.rs (OpenAI) and Pi's agent-loop.ts.
Each user message creates a Turn with independent lifecycle.
Turns can be paused (awaiting approval), resumed, cancelled, or forked.

This replaces the one-shot Task model with a rich conversation model.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Callable

import structlog

from packages.kernel.platform import Platform

logger = structlog.get_logger(__name__)


class TurnStatus(str, Enum):
    """Turn lifecycle states (state machine)."""

    PENDING = "pending"       # Created, waiting to execute
    ACTIVE = "active"         # Currently executing (LLM or tools)
    PAUSED = "paused"         # Paused (awaiting approval or user input)
    RESUMING = "resuming"     # Transitioning from paused to active
    COMPLETED = "completed"   # Successfully finished
    FAILED = "failed"         # Failed with error
    CANCELLED = "cancelled"   # Cancelled by user

    @property
    def is_terminal(self) -> bool:
        return self in (TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELLED)

    @property
    def is_active_or_paused(self) -> bool:
        return self in (TurnStatus.ACTIVE, TurnStatus.PAUSED, TurnStatus.RESUMING)


# Valid state transitions
VALID_TRANSITIONS: dict[TurnStatus, set[TurnStatus]] = {
    TurnStatus.PENDING: {TurnStatus.ACTIVE, TurnStatus.CANCELLED},
    TurnStatus.ACTIVE: {
        TurnStatus.PAUSED,
        TurnStatus.COMPLETED,
        TurnStatus.FAILED,
        TurnStatus.CANCELLED,
    },
    TurnStatus.PAUSED: {
        TurnStatus.RESUMING,
        TurnStatus.CANCELLED,
        TurnStatus.FAILED,
    },
    TurnStatus.RESUMING: {
        TurnStatus.ACTIVE,
        TurnStatus.FAILED,
        TurnStatus.CANCELLED,
    },
    TurnStatus.COMPLETED: set(),  # Terminal
    TurnStatus.FAILED: set(),     # Terminal
    TurnStatus.CANCELLED: set(),  # Terminal
}


class TurnContext:
    """Environment snapshot for a Turn execution.

    Captured at Turn start so the Turn has a consistent view even if
    the environment changes mid-execution.
    """

    def __init__(self):
        self.platform = Platform.name()
        self.home_dir = str(Platform.home_dir())
        self.desktop_dir = str(Platform.desktop_dir())
        self.workspace_dir = str(Platform.workspace_dir())
        self.timestamp = datetime.now(UTC)
        self.metadata: dict[str, Any] = {}

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "home_dir": self.home_dir,
            "desktop_dir": self.desktop_dir,
            "workspace_dir": self.workspace_dir,
            "timestamp": self.timestamp.isoformat(),
            "metadata": self.metadata,
        }


class ToolCall:
    """A tool invocation within a Turn."""

    def __init__(
        self,
        tool_name: str,
        args: dict[str, Any],
        step_id: int = 0,
    ):
        self.id = uuid.uuid4().hex[:12]
        self.tool_name = tool_name
        self.args = args
        self.step_id = step_id
        self.status = "pending"  # pending/running/completed/failed
        self.result: Any = None
        self.error: str | None = None
        self.started_at: datetime | None = None
        self.completed_at: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tool_name": self.tool_name,
            "args": self.args,
            "step_id": self.step_id,
            "status": self.status,
            "result": str(self.result)[:500] if self.result else None,
            "error": self.error,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }


class Turn:
    """A single conversation turn with full lifecycle management."""

    def __init__(
        self,
        session_id: str,
        user_input: str,
        turn_id: str | None = None,
        parent_turn_id: str | None = None,
    ):
        self.id = turn_id or uuid.uuid4().hex
        self.session_id = session_id
        self.parent_turn_id = parent_turn_id
        self.user_input = user_input
        self.status = TurnStatus.PENDING
        self.context = TurnContext()
        self.tool_calls: list[ToolCall] = []
        self.result: str | None = None
        self.error: str | None = None
        self.intent: str | None = None  # "info" | "task" | "reminder" | ...
        self.created_at = datetime.now(UTC)
        self.started_at: datetime | None = None
        self.completed_at: datetime | None = None
        self._cancel_event = asyncio.Event()
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # Start unpaused

    # ── State Management ─────────────────────────────────────────

    def transition(self, new_status: TurnStatus) -> bool:
        """Attempt to transition to a new status. Returns False if invalid."""
        valid = VALID_TRANSITIONS.get(self.status, set())
        if new_status not in valid:
            logger.warning(
                "Invalid turn transition",
                turn_id=self.id,
                from_status=self.status.value,
                to_status=new_status.value,
            )
            return False

        old = self.status
        self.status = new_status

        if new_status == TurnStatus.ACTIVE and self.started_at is None:
            self.started_at = datetime.now(UTC)
        if new_status in (TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELLED):
            self.completed_at = datetime.now(UTC)

        logger.info(
            "Turn transition",
            turn_id=self.id,
            from_status=old.value,
            to_status=new_status.value,
        )
        return True

    # ── Control ──────────────────────────────────────────────────

    async def cancel(self) -> bool:
        """Request cancellation. The executing code should check is_cancelled()."""
        if self.status.is_terminal:
            return False
        self._cancel_event.set()
        return self.transition(TurnStatus.CANCELLED)

    def pause(self) -> bool:
        """Pause the turn (e.g., awaiting approval)."""
        self._pause_event.clear()
        return self.transition(TurnStatus.PAUSED)

    def resume(self) -> bool:
        """Resume a paused turn (e.g., approval granted)."""
        self._pause_event.set()
        return self.transition(TurnStatus.RESUMING) and self.transition(TurnStatus.ACTIVE)

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    async def wait_if_paused(self) -> bool:
        """Wait while paused. Returns False if cancelled during pause."""
        await self._pause_event.wait()
        return not self.is_cancelled

    async def check_cancelled(self) -> bool:
        """Check for cancellation (non-blocking). Call periodically during execution."""
        if self.is_cancelled:
            return True
        # Allow pause to take effect
        if not self._pause_event.is_set():
            return not await self.wait_if_paused()
        return False

    # ── Tool Calls ───────────────────────────────────────────────

    def add_tool_call(self, tool_name: str, args: dict) -> ToolCall:
        call = ToolCall(tool_name, args, step_id=len(self.tool_calls))
        self.tool_calls.append(call)
        return call

    # ── Serialization ────────────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "parent_turn_id": self.parent_turn_id,
            "status": self.status.value,
            "user_input": self.user_input,
            "intent": self.intent,
            "result": self.result,
            "error": self.error,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
            "context": self.context.to_dict(),
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Turn:
        """Reconstruct a Turn from serialized data."""
        turn = cls(
            session_id=data["session_id"],
            user_input=data["user_input"],
            turn_id=data["id"],
            parent_turn_id=data.get("parent_turn_id"),
        )
        turn.status = TurnStatus(data["status"])
        turn.intent = data.get("intent")
        turn.result = data.get("result")
        turn.error = data.get("error")
        turn.created_at = datetime.fromisoformat(data["created_at"])
        if data.get("started_at"):
            turn.started_at = datetime.fromisoformat(data["started_at"])
        if data.get("completed_at"):
            turn.completed_at = datetime.fromisoformat(data["completed_at"])
        return turn


class Session:
    """A conversation session containing multiple Turns."""

    def __init__(self, session_id: str | None = None, user_id: str = "default"):
        self.id = session_id or uuid.uuid4().hex
        self.user_id = user_id
        self.turns: list[Turn] = []
        self.created_at = datetime.now(UTC)
        self.last_active_at = datetime.now(UTC)

    def add_turn(self, turn: Turn) -> None:
        self.turns.append(turn)
        self.last_active_at = datetime.now(UTC)

    def get_turn(self, turn_id: str) -> Turn | None:
        for t in self.turns:
            if t.id == turn_id:
                return t
        return None

    def get_active_turn(self) -> Turn | None:
        for t in self.turns:
            if t.status.is_active_or_paused:
                return t
        return None

    @property
    def total_turns(self) -> int:
        return len(self.turns)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "total_turns": self.total_turns,
            "created_at": self.created_at.isoformat(),
            "last_active_at": self.last_active_at.isoformat(),
            "turns": [t.to_dict() for t in self.turns[-20:]],  # Last 20 turns
        }


class TurnManager:
    """Central manager for Sessions and Turns.

    In-memory store with optional persistence hook.
    """

    def __init__(self):
        self._sessions: dict[str, Session] = {}
        self._persistence_hook: Callable[[Turn], None] | None = None

    def set_persistence(self, hook: Callable[[Turn], None]) -> None:
        """Set a persistence callback (e.g., save to DB)."""
        self._persistence_hook = hook

    # ── Session Management ───────────────────────────────────────

    def get_or_create_session(self, session_id: str | None = None, user_id: str = "default") -> Session:
        if session_id and session_id in self._sessions:
            return self._sessions[session_id]
        session = Session(session_id, user_id)
        self._sessions[session.id] = session
        return session

    def get_session(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    # ── Turn Management ──────────────────────────────────────────

    async def start_turn(self, session_id: str, user_input: str) -> Turn:
        """Create and start a new Turn in a Session."""
        session = self.get_or_create_session(session_id)

        # Check if there's an active turn — cancel it (user moved on)
        active = session.get_active_turn()
        if active:
            await self.cancel_turn(active.id)

        turn = Turn(session_id=session_id, user_input=user_input)
        session.add_turn(turn)
        turn.transition(TurnStatus.ACTIVE)

        if self._persistence_hook:
            self._persistence_hook(turn)

        logger.info(
            "Turn started",
            turn_id=turn.id,
            session_id=session_id,
            input_length=len(user_input),
        )
        return turn

    async def cancel_turn(self, turn_id: str) -> bool:
        """Cancel a Turn by ID."""
        for session in self._sessions.values():
            turn = session.get_turn(turn_id)
            if turn:
                success = await turn.cancel()
                if success:
                    logger.info("Turn cancelled", turn_id=turn_id)
                return success
        return False

    def pause_turn(self, turn_id: str) -> bool:
        """Pause a Turn (e.g., awaiting approval)."""
        for session in self._sessions.values():
            turn = session.get_turn(turn_id)
            if turn:
                return turn.pause()
        return False

    def resume_turn(self, turn_id: str) -> bool:
        """Resume a paused Turn (e.g., approval granted)."""
        for session in self._sessions.values():
            turn = session.get_turn(turn_id)
            if turn:
                return turn.resume()
        return False

    def fork_turn(self, turn_id: str) -> Turn | None:
        """Fork a Turn — create a new Turn with the same input but new context.

        The forked Turn starts from the same user input but can take a
        different path (e.g., "try a different approach").
        """
        for session in self._sessions.values():
            original = session.get_turn(turn_id)
            if original:
                fork = Turn(
                    session_id=original.session_id,
                    user_input=original.user_input,
                    parent_turn_id=original.id,
                )
                session.add_turn(fork)
                return fork
        return None

    def get_turn(self, turn_id: str) -> Turn | None:
        """Get a Turn by ID across all sessions."""
        for session in self._sessions.values():
            turn = session.get_turn(turn_id)
            if turn:
                return turn
        return None

    def get_turn_history(self, session_id: str) -> list[Turn]:
        """Get all Turns for a Session."""
        session = self._sessions.get(session_id)
        return session.turns if session else []

    # ── Introspection ────────────────────────────────────────────

    @property
    def total_sessions(self) -> int:
        return len(self._sessions)

    @property
    def total_turns(self) -> int:
        return sum(len(s.turns) for s in self._sessions.values())

    def get_stats(self) -> dict:
        all_turns = [t for s in self._sessions.values() for t in s.turns]
        return {
            "sessions": self.total_sessions,
            "turns": self.total_turns,
            "active": sum(1 for t in all_turns if t.status == TurnStatus.ACTIVE),
            "paused": sum(1 for t in all_turns if t.status == TurnStatus.PAUSED),
            "completed": sum(1 for t in all_turns if t.status == TurnStatus.COMPLETED),
            "failed": sum(1 for t in all_turns if t.status == TurnStatus.FAILED),
            "cancelled": sum(1 for t in all_turns if t.status == TurnStatus.CANCELLED),
        }


# Singleton instance
_turn_manager: TurnManager | None = None


def get_turn_manager() -> TurnManager:
    """Get or create the global TurnManager instance."""
    global _turn_manager
    if _turn_manager is None:
        _turn_manager = TurnManager()
    return _turn_manager

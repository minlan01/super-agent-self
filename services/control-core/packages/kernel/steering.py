"""Steering Hub — mid-execution user redirection (Pi steering pattern).

The user's message posted while a task is running is queued here; the
executor drains the queue between steps and redirects the remaining work
via a steering re-plan ("stop what's left, here's the new direction"),
instead of forcing the user to wait out or cancel the whole task.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class SteeringMessage:
    message: str
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {"message": self.message, "ts": self.ts}


class SteeringHub:
    def __init__(self, max_per_task: int = 20) -> None:
        self._queues: dict[str, deque[SteeringMessage]] = {}
        self._lock = threading.Lock()
        self._max = max_per_task

    def post(self, task_id: str, message: str) -> bool:
        with self._lock:
            dq = self._queues.setdefault(task_id, deque())
            if len(dq) >= self._max:
                return False
            dq.append(SteeringMessage(message=message[:2000]))
            return True

    def drain(self, task_id: str) -> list[SteeringMessage]:
        with self._lock:
            dq = self._queues.pop(task_id, None)
            return list(dq or [])

    def peek_count(self, task_id: str) -> int:
        with self._lock:
            return len(self._queues.get(task_id, ()))


_steering: SteeringHub | None = None


def get_steering_hub() -> SteeringHub:
    global _steering
    if _steering is None:
        _steering = SteeringHub()
    return _steering

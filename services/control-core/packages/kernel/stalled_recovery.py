"""Stalled Task Recovery — 4-stage auto-healing (N1, agent_tianshu pattern).

180s → auto-retry  |  360s → warn + escalate  |  540s → critical  |  720s → rollback

Runs inside the heartbeat thread (already pulses every interval). Each
pass checks for tasks stuck in non-terminal states and applies the
appropriate escalation level based on elapsed time since last update.

A2: tool-loop trigger (BaiLongma 8-window/2-unique rule). A looping
task keeps writing steps, so its `elapsed` never reaches STAGE1_RETRY_S
and elapsed-based staging alone never fires; tasks whose last 8
finished steps cycle through at most 2 distinct (tool, args) actions
are flagged (loop=True) in the same stalled list. This step is
detection + alerting only — wiring a remedy is a later slice.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Sequence

logger = logging.getLogger(__name__)

STAGE1_RETRY_S = 180
STAGE2_WARN_S = 360
STAGE3_CRIT_S = 540
STAGE4_ROLLBACK_S = 720

NON_TERMINAL = {"pending", "planning", "executing", "awaiting_approval"}

# A2: BaiLongma TOOL_LOOP_LIMITS semantics — a loop is declared only when
# the sliding window holds loopWindowSize calls AND at most
# loopUniqueThreshold distinct (tool, canonical_args) fingerprints.
LOOP_WINDOW = 8
LOOP_MAX_UNIQUE = 2


def canonical_args(args: Any) -> str:
    """Stable serialization of step args for loop fingerprints.

    sort_keys makes argument key order irrelevant (the same call may be
    planned with keys in any order); unserializable values fall back to
    repr so fingerprinting never raises.
    """
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(args)


def detect_tool_loop(
    recent_calls: Sequence[tuple[str, str]],
    window: int = LOOP_WINDOW,
    max_unique: int = LOOP_MAX_UNIQUE,
) -> bool:
    """True if the last `window` calls contain at most `max_unique`
    distinct (tool_name, canonical_args) fingerprints — the model is
    cycling between one or two actions instead of making progress
    (BaiLongma loopWindowSize/loopUniqueThreshold semantics).

    The window must be full: fewer than `window` calls never trigger
    (8 identical calls → True, 7 identical → False), and only the most
    recent `window` calls are examined — a loop that scrolled out of
    the window is not a loop.
    """
    calls = list(recent_calls)
    if window <= 0 or len(calls) < window:
        return False
    return len(set(calls[-window:])) <= max_unique


def _elapsed_s(ref_time: object) -> float:
    """Seconds since ref_time. SQLite returns naive datetimes for aware-UTC
    columns, so a naive value is interpreted as UTC, never as local time.

    Clamped at 0: ``time.time()`` and ``datetime.now()`` sample the clock
    through different OS paths and can differ by a few microseconds, so a
    just-created timestamp may otherwise read as a tiny negative elapsed."""
    if not isinstance(ref_time, datetime):
        return 0
    if ref_time.tzinfo is None:
        ref_time = ref_time.replace(tzinfo=UTC)
    return max(0.0, time.time() - ref_time.timestamp())


def _get_stalled_tasks() -> list[dict[str, Any]]:
    """Query non-terminal tasks with elapsed time since last step update."""
    try:
        from packages.db.session import SessionLocal
        from packages.db.models import Task, TaskStep, TaskStatus
        from sqlalchemy import select, func

        db = SessionLocal()
        try:
            tasks = db.execute(
                select(Task).where(Task.status.in_([
                    TaskStatus.PENDING, TaskStatus.PLANNING,
                    TaskStatus.EXECUTING, TaskStatus.AWAITING_APPROVAL,
                ])).order_by(Task.updated_at.desc()).limit(10)
            ).scalars().all()
            out = []
            for task in tasks:
                # get latest step update time
                latest = db.execute(
                    select(func.max(TaskStep.updated_at)).where(TaskStep.task_id == task.id)
                ).scalar()
                ref_time = latest or task.created_at
                if ref_time is None:
                    continue
                elapsed = _elapsed_s(ref_time)
                if elapsed >= STAGE1_RETRY_S:
                    out.append({
                        "task_id": task.id,
                        "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                        "goal": (task.goal or "")[:60],
                        "elapsed_s": int(elapsed),
                        "stage": _stage_for(elapsed),
                    })
            # A2: merge in tool-loop tasks — active stalls the elapsed
            # check above can never observe (looping steps keep touching
            # updated_at, so elapsed stays below STAGE1_RETRY_S forever).
            # Reuses this session and task list; no second session/query.
            return _merge_loop_entries(out, _get_looping_tasks(db, tasks))
        finally:
            db.close()
    except Exception:
        logger.debug("stalled task scan failed", exc_info=True)
        return []


def _merge_loop_entries(
    stalled: list[dict[str, Any]],
    loops: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge loop detections into the stalled list: flag existing entries, append new ones."""
    by_id = {t["task_id"]: t for t in stalled}
    for lt in loops:
        existing = by_id.get(lt["task_id"])
        if existing is not None:
            existing["loop"] = True
            existing["unique_actions"] = lt["unique_actions"]
        else:
            stalled.append(lt)
    return stalled


def _stage_for(elapsed: float) -> int:
    if elapsed < STAGE1_RETRY_S:
        return 0
    if elapsed >= STAGE4_ROLLBACK_S:
        return 4
    if elapsed >= STAGE3_CRIT_S:
        return 3
    if elapsed >= STAGE2_WARN_S:
        return 2
    return 1


def _get_looping_tasks(db: Any, tasks: Sequence[Any]) -> list[dict[str, Any]]:
    """A2: tasks whose recent finished steps cycle through too few
    distinct actions.

    `db` and `tasks` come from the caller's session (single-session
    rule — this never opens or closes its own). Only EXECUTING tasks are
    scanned, and only COMPLETED/FAILED steps are fingerprinted: plan
    skeletons (PENDING), replan SKIPPED rows and bookkeeping steps must
    not masquerade as repeated tool calls. The newest LOOP_WINDOW
    finished steps (created_at desc, step_order as tiebreak) are
    replayed oldest-first as (tool_name, canonical_args) fingerprints
    through detect_tool_loop. Loop tasks enter the stalled list at
    stage 1 with loop=True — detection + alerting only; recovery wiring
    is a later slice.
    """
    try:
        from sqlalchemy import select

        from packages.db.models import StepStatus, TaskStatus, TaskStep
    except Exception:
        logger.debug("tool loop scan unavailable", exc_info=True)
        return []

    out = []
    for task in tasks:
        try:
            if task.status != TaskStatus.EXECUTING:
                continue
            rows = db.execute(
                select(TaskStep.tool_name, TaskStep.args)
                .where(
                    TaskStep.task_id == task.id,
                    TaskStep.status.in_([StepStatus.COMPLETED, StepStatus.FAILED]),
                )
                .order_by(TaskStep.created_at.desc(), TaskStep.step_order.desc())
                .limit(LOOP_WINDOW)
            ).all()
            calls = [(name, canonical_args(args)) for name, args in reversed(rows)]
            if not detect_tool_loop(calls):
                continue
            # recency sits on the already-loaded task row — no second
            # max(updated_at) query here (the merge discards this elapsed
            # for tasks that already appear in the stalled list anyway)
            ref_time = task.updated_at or task.created_at
            elapsed = _elapsed_s(ref_time)
            out.append({
                "task_id": task.id,
                "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                "goal": (task.goal or "")[:60],
                "elapsed_s": int(elapsed),
                "stage": 1,
                "loop": True,
                "unique_actions": len(set(calls[-LOOP_WINDOW:])),
            })
        except Exception:
            logger.debug("tool loop scan failed for task %s", task.id[:8], exc_info=True)
            continue
    return out


async def recover_stalled(task_info: dict[str, Any]) -> str:
    """Apply the appropriate recovery action for the task's stage."""
    tid = task_info["task_id"]
    stage = task_info["stage"]
    action = "none"

    if stage == 1:
        # Stage 1: auto-retry (cancel + re-execute)
        action = await _auto_retry(tid)
    elif stage == 2:
        # Stage 2: warn + notify user
        action = "warned"
        _notify(f"⚠️ 任务 {tid[:8]}… 停滞 {task_info['elapsed_s']}s，目标：{task_info['goal']}。若持续将自动回滚。")
    elif stage == 3:
        # Stage 3: critical — prepare for rollback
        action = "critical"
        _notify(f"🔴 任务 {tid[:8]}… 停滞 {task_info['elapsed_s']}s，即将自动回滚！")
    elif stage >= 4:
        # Stage 4: cancel + rollback to checkpoint
        action = await _rollback(tid)

    logger.info("stalled recovery stage=%d action=%s task=%s", stage, action, tid[:8])
    return action


async def _auto_retry(task_id: str) -> str:
    """Cancel the stalled task and re-execute from scratch."""
    try:
        from packages.db.session import SessionLocal, run_async
        from packages.db.models import TaskStatus
        from packages.db.repositories.task_repo import TaskRepository

        db = SessionLocal()
        try:
            task = TaskRepository.get_by_id(db, task_id, include_steps=False)
            if task is None or task.status.value not in NON_TERMINAL:
                return "skip_already_terminal"
            # transition to cancelled
            TaskRepository.atomic_status_transition(
                db, task_id, task.status, TaskStatus.CANCELLED,
            )
            db.commit()
        finally:
            db.close()
        # re-execute
        from apps.api_server.dependencies import get_orchestrator
        from packages.executor.tools.base import ExecutionContext

        orchestrator = get_orchestrator()
        context = ExecutionContext(
            task_id=task_id, step_id="recovery", principal_id="default", edition="personal",
        )
        if hasattr(orchestrator, "execute_existing"):
            import asyncio
            coro = orchestrator.execute_existing(task_id, context=context)
            try:
                asyncio.get_event_loop()
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    pool.submit(asyncio.run, coro).result(timeout=5)
            except RuntimeError:
                asyncio.run(coro)
        return "retried"
    except Exception as e:
        logger.warning("auto-retry failed for %s: %s", task_id[:8], e)
        return f"retry_failed:{e}"


async def _rollback(task_id: str) -> str:
    """Stage 4: cancel + restore the latest checkpoint."""
    try:
        # cancel first
        from packages.db.session import SessionLocal
        from packages.db.models import TaskStatus
        from packages.db.repositories.task_repo import TaskRepository

        db = SessionLocal()
        try:
            task = TaskRepository.get_by_id(db, task_id, include_steps=False)
            if task and task.status.value in NON_TERMINAL:
                TaskRepository.atomic_status_transition(db, task_id, task.status, TaskStatus.CANCELLED)
                db.commit()
        finally:
            db.close()

        # restore latest checkpoint
        from packages.kernel.checkpoint import get_checkpoint_manager

        mgr = get_checkpoint_manager()
        ckpts = mgr.list_checkpoints(task_id)
        if ckpts:
            result = mgr.restore(task_id, ckpts[0]["id"])
            _notify(
                f"🔄 任务 {task_id[:8]}… 已自动回滚到检查点 {ckpts[0]['id'][:12]}…"
                f"（恢复 {len(result.get('restored', []))} 个文件）"
            )
            return f"rolled_back:{len(result.get('restored', []))}_files"
        _notify(f"🔄 任务 {task_id[:8]}… 已取消（无检查点可回滚）")
        return "cancelled_no_checkpoint"
    except Exception as e:
        logger.warning("rollback failed for %s: %s", task_id[:8], e)
        return f"rollback_failed:{e}"


def _notify(message: str) -> None:
    try:
        from packages.notification.notification_service import notification_service

        notification_service.create(
            user_id="default", type="warning", title="停滞自愈", message=message,
        )
    except Exception:
        pass

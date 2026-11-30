"""Stalled Task Recovery — 4-stage auto-healing (N1, agent_tianshu pattern).

180s → auto-retry  |  360s → warn + escalate  |  540s → critical  |  720s → rollback

Runs inside the heartbeat thread (already pulses every interval). Each
pass checks for tasks stuck in non-terminal states and applies the
appropriate escalation level based on elapsed time since last update.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

STAGE1_RETRY_S = 180
STAGE2_WARN_S = 360
STAGE3_CRIT_S = 540
STAGE4_ROLLBACK_S = 720

NON_TERMINAL = {"pending", "planning", "executing", "awaiting_approval"}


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
                ])).limit(10)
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
                elapsed = (time.time() - ref_time.timestamp()) if hasattr(ref_time, "timestamp") else 0
                if elapsed >= STAGE1_RETRY_S:
                    out.append({
                        "task_id": task.id,
                        "status": task.status.value if hasattr(task.status, "value") else str(task.status),
                        "goal": (task.goal or "")[:60],
                        "elapsed_s": int(elapsed),
                        "stage": _stage_for(elapsed),
                    })
            return out
        finally:
            db.close()
    except Exception:
        logger.debug("stalled task scan failed", exc_info=True)
        return []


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
            user_id="default", ntype="warning", title="停滞自愈", message=message,
        )
    except Exception:
        pass

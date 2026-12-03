"""Executor Service 鈥?orchestrates execution of a plan's steps with retry and re-planning."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any

import structlog

from packages.agent_core.schemas import (
    AuditEventCreate,
    TaskStepCreate,
    TaskStepUpdate,
    TaskUpdate,
)
from packages.db.models import AuditEventType, StepStatus, TaskStatus
from packages.db.repositories.audit_repo import AuditRepository
from packages.db.repositories.task_repo import TaskRepository
from packages.db.session import run_async
from packages.executor.guardrails import get_guardrails
from packages.executor.tool_runner import ToolRunner
from packages.executor.tools.base import ExecutionContext
from packages.kernel.steering import get_steering_hub
from packages.planner.plan_validator import Plan
from packages.planner.tool_selector import record_tool_use
from packages.policy.policy_engine import PolicyEngine

logger = structlog.get_logger()

# Type for the optional execution orchestrator (avoid circular import)
ExecutionOrchestratorType = Any  # packages.execution.orchestrator.ExecutionOrchestrator


async def _ws_broadcast(task_id: str, event: str, data: dict[str, Any]) -> None:
    """Fire-and-forget WebSocket broadcast for task updates."""
    try:
        from apps.api_server.routes.ws import manager
        await manager.send_update(task_id, {"event": event, **data})
    except Exception as e:
        logger.warning("WebSocket broadcast failed for task %s: %s", task_id, e)


async def _notify(
    user_id: str,
    type: str,
    title: str,
    message: str,
    data: dict | None = None,
) -> None:
    """Fire-and-forget notification creation + WebSocket broadcast.

    Uses lazy imports to avoid circular dependencies at module level.
    """
    try:
        from packages.notification.notification_service import notification_service
        from packages.notification.ws_broadcaster import notification_broadcaster

        notification = notification_service.create(
            user_id=user_id,
            type=type,
            title=title,
            message=message,
            data=data,
        )
        await notification_broadcaster.broadcast_notification(user_id, notification)
    except Exception:
        logger.exception("Notification creation failed for user %s", user_id)

MAX_STEP_RETRIES = 1  # retry each failed step once before re-planning
MAX_REPLANS = 2  # bounded corrective re-plans per task (Hermes loop guard)
MAX_TOTAL_STEPS = 30  # iteration budget: plan + retries + recovery steps combined
MAX_STEERING_REPLANS = 3  # user redirections honored per task (Pi steering)
MAX_CONCURRENT_TASKS = 5
_DEFAULT_STEP_TIMEOUT = 300  # 5-minute default per step execution


def _get_step_timeout() -> int:
    """Read step timeout from config, fallback to default."""
    try:
        from packages.config import get_settings
        return getattr(get_settings(), "step_timeout_seconds", _DEFAULT_STEP_TIMEOUT)
    except Exception:
        return _DEFAULT_STEP_TIMEOUT


class ExecutorService:
    def __init__(
        self,
        tool_runner: ToolRunner,
        policy_engine: PolicyEngine,
        planner: Any | None = None,
        max_concurrent_tasks: int = MAX_CONCURRENT_TASKS,
        step_timeout: int | None = None,
        execution_orchestrator: ExecutionOrchestratorType | None = None,
    ):
        self.tool_runner = tool_runner
        self.policy_engine = policy_engine
        self.planner = planner
        self._semaphore = asyncio.Semaphore(max_concurrent_tasks)
        self._step_timeout = step_timeout
        self._test_db: Any | None = None  # legacy compat 鈥?no longer set by _ra (S1 fix)
        self._execution_orchestrator = execution_orchestrator
        self._guardrails = get_guardrails()

    # Thread-safe DB helper: each call uses an independent session in production.
    # S1 fix: the passed session is used locally only 鈥?no instance-level
    # mutable state that concurrent tasks could overwrite.
    def _ra(self, _db=None):
        """Return a bound run_async; the optional shared session is captured
        in a closure (NOT stored on self) so concurrent calls never race."""
        if _db is not None:

            async def _ra_bound(func, *args, **kwargs):
                return await run_async(func, *args, _db=_db, **kwargs)

            _ra_bound._db = _db  # read by tool_runner/orchestrator call sites
            return _ra_bound
        return run_async

    async def execute_plan(
        self,
        task_id: str,
        plan: Plan,
        context: ExecutionContext,
        db: Any = None,  # shared session for test backward-compat
    ) -> dict[str, Any]:
        """Execute all steps of a plan sequentially.

        Uses a semaphore to limit concurrent task executions.
        """
        ra = self._ra(db)
        async with self._semaphore:
            try:
                return await self._execute_plan_inner(task_id, plan, context, ra)
            except asyncio.CancelledError:
                logger.warning("Task %s: execution cancelled mid-plan", task_id)
                await self._finalize_task(task_id, [], failed=True, cancelled=True, ra=ra)
                raise

    async def _execute_plan_inner(
        self,
        task_id: str,
        plan: Plan,
        context: ExecutionContext,
        ra,
    ) -> dict[str, Any]:
        logger.info("Task %s: starting execution with %d steps", task_id, len(plan.steps))
        from packages.kernel import rollout as _rollout

        _rollout.append(task_id, "task_started", {
            "steps": len(plan.steps),
            "goal_steps": [
                {"step_id": s.step_id, "tool": s.tool_name}
                for s in plan.steps
            ],
        })
        plan_start = time.perf_counter()
        results = []
        failed = False
        cancelled = False
        awaiting_approval = False
        replans_used = 0
        steps_executed = 0
        steering_notes: list[str] = []
        steering_replans = 0
        redirected = False

        for plan_step in plan.steps:
            if failed or redirected:
                step = await ra(
                    TaskRepository.add_step, task_id, TaskStepCreate(
                        step_order=plan_step.step_id,
                        tool_name=plan_step.tool_name,
                        args=plan_step.args,
                    )
                )
                await ra(
                    TaskRepository.update_step, step.id, TaskStepUpdate(status=StepStatus.SKIPPED)
                )
                continue

            current_task = await ra(TaskRepository.get_by_id, task_id, False)
            if current_task and current_task.status == TaskStatus.CANCELLED:
                logger.info("Task %s: cancelled 鈥?skipping remaining steps", task_id)
                failed = True
                cancelled = True
                continue

            # F2-9 e-stop: refuse to continue while the sentinel file exists
            try:
                from packages.kernel.watchdog_tools import is_estopped

                if is_estopped():
                    logger.warning("Task %s: E-STOP active 鈥?halting execution", task_id)
                    failed = True
                    cancelled = True
                    continue
            except Exception:
                pass

            # B1 steering (Pi pattern): drain user redirection posted while
            # the task runs; finish here, re-plan the redirected goal, and
            # skip the remaining original steps.
            steer_msgs = get_steering_hub().drain(task_id)
            if steer_msgs:
                steering_notes.extend(m.message for m in steer_msgs)
                if steering_replans < MAX_STEERING_REPLANS and self.planner is not None:
                    steering_replans += 1
                    logger.info(
                        "Task %s: steered with %d message(s) — re-planning",
                        task_id, len(steer_msgs),
                    )
                    self._emit_steered(context, steering_notes)
                    steered_plan = await self._steering_replan(
                        task_id, plan_step, steering_notes, context, ra,
                    )
                    if steered_plan is not None:
                        steered_results = await self._execute_recovery(
                            task_id, steered_plan, context, ra,
                        )
                        steps_executed += len(steered_plan.steps)
                        results.extend(steered_results)
                        if any(r.get("status") == "failed" for r in steered_results):
                            failed = True
                    else:
                        failed = True
                else:
                    # S9: steering dropped — notify + audit (was silent success)
                    logger.warning(
                        "Task %s: steering dropped (limit %d reached or no planner); "
                        "user messages: %s",
                        task_id, MAX_STEERING_REPLANS, steering_notes[-3:],
                    )
                    try:
                        from packages.kernel.event_bus import emit_warning, get_event_bus

                        emit_warning(
                            get_event_bus(),
                            getattr(context, "principal_id", "") or "default",
                            f"任务 {task_id[:8]}… 的转向指令已达上限，剩余指令被跳过",
                            task_id=task_id,
                        )
                    except Exception:
                        pass
                redirected = True
                continue

            # Iteration budget (Hermes pattern): plan + retries + recovery
            # combined must never run unbounded.
            if steps_executed >= MAX_TOTAL_STEPS:
                logger.warning(
                    "Task %s: iteration budget exhausted (%d steps) 鈥?stopping",
                    task_id, steps_executed,
                )
                failed = True
                continue
            steps_executed += 1

            # Guardrails: block a step whose exact (tool, args) signature has
            # already failed repeatedly 鈥?the classic identical-retry loop.
            blocked, block_msg = self._guardrails.precheck(
                task_id, plan_step.tool_name, plan_step.args,
            )
            if blocked:
                step = await ra(
                    TaskRepository.add_step, task_id, TaskStepCreate(
                        step_order=plan_step.step_id,
                        tool_name=plan_step.tool_name,
                        args=plan_step.args,
                    )
                )
                await ra(
                    TaskRepository.update_step, step.id, TaskStepUpdate(
                        status=StepStatus.FAILED, error=block_msg,
                    )
                )
                step_result = {
                    "step": plan_step.step_id,
                    "tool": plan_step.tool_name,
                    "status": "failed",
                    "reason": block_msg,
                }
                should_fail, step_waiting = True, False
            else:
                # Checkpoint: snapshot files this write step is about to touch
                self._checkpoint_write_step(task_id, plan_step)
                item = f"step {plan_step.step_id}:{plan_step.tool_name}"
                try:
                    from packages.kernel.event_bus import emit_item_started, get_event_bus

                    emit_item_started(
                        get_event_bus(),
                        getattr(context, "principal_id", "") or "default",
                        item,
                    )
                except Exception:
                    pass

                # F2-1: plugin on_tool_call hooks 鈥?may rewrite args or veto
                try:
                    from packages.kernel.plugin_hooks import (
                        HookBlocked,
                        run_tool_call_hooks,
                    )

                    hooked_args = await run_tool_call_hooks(
                        plan_step.tool_name, dict(plan_step.args or {}),
                    )
                    if hooked_args != (plan_step.args or {}):
                        logger.info(
                            "Task %s: hook rewrote args for %s",
                            task_id, plan_step.tool_name,
                        )
                        plan_step.args = hooked_args
                except HookBlocked as blocked:
                    logger.warning(
                        "Task %s: tool %s vetoed by hook: %s",
                        task_id, plan_step.tool_name, blocked,
                    )
                    step = await ra(
                        TaskRepository.add_step, task_id, TaskStepCreate(
                            step_order=plan_step.step_id,
                            tool_name=plan_step.tool_name,
                            args=plan_step.args,
                        )
                    )
                    await ra(
                        TaskRepository.update_step, step.id, TaskStepUpdate(
                            status=StepStatus.REJECTED,
                            error=f"vetoed by plugin hook: {blocked}",
                        )
                    )
                    step_result = {
                        "step": plan_step.step_id,
                        "tool": plan_step.tool_name,
                        "status": "rejected",
                        "reason": f"vetoed by plugin hook: {blocked}",
                    }
                    should_fail, step_waiting = True, False
                    record_tool_use(
                        getattr(context, "principal_id", "") or "default",
                        plan_step.tool_name,
                    )
                    results.append(step_result)
                    _rollout.append(task_id, "step", {
                        "step": plan_step.step_id, "tool": plan_step.tool_name,
                        "status": "rejected_hook",
                    })
                    continue

                step_result, should_fail, step_waiting = await self._execute_single_step(
                    task_id, plan_step, context, ra,
                )
                # ActionLog keep-alive: recently used tools stay injected
                # for the next planning call (BaiLongma pattern).
                record_tool_use(
                    getattr(context, "principal_id", "") or "default",
                    plan_step.tool_name,
                )
                # F2-1: plugin on_tool_result hooks 鈥?may rewrite the output
                try:
                    from packages.kernel.plugin_hooks import run_tool_result_hooks

                    raw = step_result.get("_raw_result")
                    if raw is not None and raw.output:
                        rewritten = run_tool_result_hooks(
                            plan_step.tool_name, bool(raw.success), str(raw.output),
                        )
                        if rewritten != str(raw.output):
                            raw.output = rewritten
                            step_result["output"] = rewritten
                except Exception:
                    pass

            results.append(step_result)
            _rollout.append(task_id, "step", {
                "step": plan_step.step_id, "tool": plan_step.tool_name,
                "status": step_result.get("status"),
            })
            if step_waiting:
                awaiting_approval = True
                break

            # Unified failure handling. The gateway path signals failure via
            # should_fail; the legacy path returns should_fail=False on tool
            # failure, so also inspect the raw result.
            raw_result = step_result.get("_raw_result")
            step_failed = (
                should_fail
                or step_result.get("status") == "failed"
                or (raw_result is not None and not raw_result.success)
            )
            try:
                from packages.kernel.event_bus import emit_item_completed, get_event_bus

                emit_item_completed(
                    get_event_bus(),
                    getattr(context, "principal_id", "") or "default",
                    f"step {plan_step.step_id}:{plan_step.tool_name}",
                    success=not step_failed,
                )
            except Exception:
                pass
            if step_failed:
                failed = True
                error = (
                    raw_result.error
                    if raw_result is not None and getattr(raw_result, "error", None)
                    else None
                ) or step_result.get("reason") or "unknown error"
                self._guardrails.record_failure(
                    task_id, plan_step.tool_name, plan_step.args, error,
                )
                # Bounded corrective re-plan: feed the failure back to the
                # planner instead of failing the whole task on the first
                # broken step. (Previously only reachable on the legacy path.)
                if (
                    replans_used < MAX_REPLANS
                    and self.planner is not None
                    and not self._guardrails.should_halt(task_id, plan_step.tool_name)
                ):
                    replans_used += 1
                    hint = self._guardrails.recovery_hint(plan_step.tool_name)
                    summary = self._guardrails.failure_summary(task_id, plan_step.tool_name)
                    recovery_plan = await self._try_replan(
                        task_id, plan_step, error, context, ra,
                        extra_context=f"{summary}\n{hint}" if summary else hint,
                    )
                    if recovery_plan is not None:
                        recovery_results = await self._execute_recovery(
                            task_id, recovery_plan, context, ra,
                        )
                        steps_executed += len(recovery_plan.steps)
                        results.extend(recovery_results)
                        if any(r.get("status") == "failed" for r in recovery_results):
                            failed = True
                        else:
                            # corrective steps succeeded 鈥?resume the original plan
                            failed = False
                continue

        plan_duration = time.perf_counter() - plan_start
        if awaiting_approval:
            await self._mark_task_awaiting_approval(task_id, results, ra)
            return {
                "task_id": task_id,
                "results": results,
                "success": False,
                "awaiting_approval": True,
            }

        # B3 TurnDiff (Codex pattern): summarize what this task changed on
        # disk 鈥?collected from step artifacts, diffed against the newest
        # pre-write checkpoint for each file, emitted as a task.diff event.
        touched: list[str] = []
        for r in results:
            for a in (r.get("artifacts") or []):
                if isinstance(a, str) and a not in touched:
                    touched.append(a)
        turn_diff = self._build_turn_diff(task_id, touched) if touched else None
        if turn_diff:
            try:
                from packages.kernel.event_bus import Event, EventType, get_event_bus

                get_event_bus().emit(Event(
                    type=EventType.TASK_DIFF,
                    session_id=getattr(context, "principal_id", "") or "default",
                    data=turn_diff,
                ))
            except Exception:
                pass

        # F2-11 verification recipe (Hermes verify pattern): deterministic
        # delivery self-check 鈥?artifacts exist, non-empty, and any
        # 銆屽唴瀹瑰寘鍚?X / contains X銆?clause in the goal is present in a
        # text artifact. Failures emit a warning event (not task failure).
        delivery_check = await self._verify_delivery(task_id, results, ra)

        await self._finalize_task(task_id, results, failed, cancelled, ra=ra, plan_duration=plan_duration)
        _rollout.append(task_id, "task_failed" if failed else "task_finished", {
            "results": len(results),
            **({"turn_diff_files": [f["file"] for f in turn_diff["files"]]} if turn_diff else {}),
        })
        # F2-10: async background review after finalize (fire-and-forget)
        try:
            from packages.kernel.review_engine import start_background_review

            start_background_review(task_id)
        except Exception:
            pass

        # N2: skill extraction from successful task (fire-and-forget)
        if not failed:
            try:
                from packages.kernel.skill_lifecycle import extract_from_rollout

                task_row = await ra(TaskRepository.get_by_id, task_id, False)
                if task_row is not None:
                    extract_from_rollout(task_id, task_row.goal)
            except Exception:
                pass
        try:
            from packages.middleware.prometheus import registry
            registry.task_execution_duration_seconds.observe(
                plan_duration, labels={"status": "failed" if failed else "completed"}
            )
        except Exception:
            logger.debug("Prometheus metrics recording failed", exc_info=True)
        return {
            "task_id": task_id,
            "results": results,
            "success": not failed,
            **({"turn_diff": turn_diff} if turn_diff else {}),
        }

    async def _execute_single_step(
        self,
        task_id: str,
        plan_step: Any,
        context: ExecutionContext,
        ra,
    ) -> tuple[dict[str, Any], bool, bool]:
        step = await ra(
            TaskRepository.add_step, task_id, TaskStepCreate(
                step_order=plan_step.step_id,
                tool_name=plan_step.tool_name,
                args=plan_step.args,
            )
        )

        # The Gateway owns the policy decision in production.  Calling the
        # legacy policy branch first would intercept WAIT_APPROVAL and prevent
        # ApprovalRequest creation entirely.
        if self._execution_orchestrator is not None:
            result = await self._execute_via_orchestrator(
                task_id=task_id,
                step_id=step.id,
                plan_step=plan_step,
                policy_result=None,
                context=context,
                ra=ra,
            )
            result_status = getattr(result, "status", None)
            if result_status == "awaiting_approval":
                await ra(
                    TaskRepository.update_step,
                    step.id,
                    TaskStepUpdate(
                        status=StepStatus.AWAITING_APPROVAL,
                        requires_approval=True,
                        approval_request_id=getattr(result, "approval_request_id", None),
                        error=result.error,
                    ),
                )
                await ra(
                    AuditRepository.create,
                    AuditEventCreate(
                        task_id=task_id,
                        step_id=step.id,
                        event_type=AuditEventType.APPROVAL_REQUESTED,
                        detail={
                            "tool_name": plan_step.tool_name,
                            "approval_request_id": getattr(result, "approval_request_id", None),
                            "risk_level": "high",
                        },
                    ),
                )
                await _ws_broadcast(task_id, "step_awaiting_approval", {
                    "step_id": step.id,
                    "tool": plan_step.tool_name,
                    "approval_request_id": getattr(result, "approval_request_id", None),
                    "reason": result.error,
                })
                return {
                    "step": plan_step.step_id,
                    "tool": plan_step.tool_name,
                    "status": "awaiting_approval",
                    "approval_request_id": getattr(result, "approval_request_id", None),
                    "reason": result.error,
                }, False, True

            if result_status == "rejected":
                await ra(
                    TaskRepository.update_step,
                    step.id,
                    TaskStepUpdate(status=StepStatus.REJECTED, error=result.error),
                )
                return {
                    "step": plan_step.step_id,
                    "tool": plan_step.tool_name,
                    "status": "rejected",
                    "reason": result.error,
                }, True, False

            await ra(
                TaskRepository.update_step,
                step.id,
                TaskStepUpdate(
                    status=StepStatus.COMPLETED if result.success else StepStatus.FAILED,
                    result=str(result.output) if result.success and result.output is not None else None,
                    error=None if result.success else result.error,
                ),
            )
            await _ws_broadcast(task_id, "step_completed" if result.success else "step_failed", {
                "step_id": step.id, "tool": plan_step.tool_name,
                "success": result.success,
            })
            return {
                "step": plan_step.step_id,
                "tool": plan_step.tool_name,
                "status": "completed" if result.success else "failed",
                "output": result.output,
                "artifacts": result.artifacts,
                "_raw_result": result,
            }, not result.success, False

        policy_result = self.policy_engine.check(
            task_id=task_id,
            step_id=step.id,
            tool_name=plan_step.tool_name,
            args=plan_step.args,
            edition=context.edition,
            tenant_id=getattr(context, "tenant_id", "default") or "default",
        )

        if not policy_result.allowed:
            # P0.5 (G-02 fix): distinguish "denied" from "needs approval".
            # Previously, requires_approval was a returned field that the
            # executor ignored 鈥?high-risk tools executed immediately.
            # Now policy_engine returns allowed=False with requires_approval=True
            # for high-risk tools, and we suspend the step instead of rejecting.
            if policy_result.requires_approval:
                # Suspend step: mark AWAITING_APPROVAL, broadcast, do NOT execute.
                # Orchestrator.resume_after_approval (P1) will re-enter here
                # after the approval is resolved.
                await ra(
                    TaskRepository.update_step, step.id, TaskStepUpdate(
                        status=StepStatus.PENDING,  # awaiting approval; P1 adds AWAITING_APPROVAL
                        requires_approval=True,
                        error=policy_result.reason,
                    )
                )
                await ra(
                    AuditRepository.create, AuditEventCreate(
                        task_id=task_id, step_id=step.id,
                        event_type=AuditEventType.POLICY_APPROVED,  # policy passed, awaiting human
                        detail={
                            "tool_name": plan_step.tool_name,
                            "requires_approval": True,
                            "risk_level": policy_result.risk_level,
                        },
                    )
                )
                await _ws_broadcast(task_id, "step_awaiting_approval", {
                    "step_id": step.id, "tool": plan_step.tool_name,
                    "risk_level": policy_result.risk_level,
                    "reason": policy_result.reason,
                })
                logger.info(
                    "Step %s suspended awaiting approval (tool=%s risk=%s)",
                    step.id, plan_step.tool_name, policy_result.risk_level,
                )
                return {
                    "step": plan_step.step_id,
                    "tool": plan_step.tool_name,
                    "status": "awaiting_approval",
                    "reason": policy_result.reason,
                }, True, False  # legacy path; gateway path above is authoritative

            # Genuinely denied by policy
            await ra(
                TaskRepository.update_step, step.id, TaskStepUpdate(
                    status=StepStatus.REJECTED,
                    error=policy_result.reason,
                )
            )
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id, step_id=step.id,
                    event_type=AuditEventType.POLICY_REJECTED,
                    detail={"tool_name": plan_step.tool_name, "reason": policy_result.reason},
                )
            )
            await _ws_broadcast(task_id, "step_rejected", {
                "step_id": step.id, "tool": plan_step.tool_name,
                "reason": policy_result.reason,
            })
            return {
                "step": plan_step.step_id,
                "tool": plan_step.tool_name,
                "status": "rejected",
                "reason": policy_result.reason,
            }, True, False

        token_hash = hashlib.sha256(policy_result.token.encode()).hexdigest()[:32]
        await ra(
            TaskRepository.update_step, step.id, TaskStepUpdate(
                capability_token_hash=token_hash,
            )
        )
        await ra(
            AuditRepository.create, AuditEventCreate(
                task_id=task_id, step_id=step.id,
                event_type=AuditEventType.POLICY_APPROVED,
                detail={"tool_name": plan_step.tool_name},
            )
        )

        # 鈹€鈹€ P3.0-4: Route through ToolGateway when orchestrator is available 鈹€鈹€
        if self._execution_orchestrator is not None:
            result = await self._execute_via_orchestrator(
                task_id=task_id,
                step_id=step.id,
                plan_step=plan_step,
                policy_result=policy_result,
                context=context,
                ra=ra,
            )
        else:
            result = await self._execute_step_with_retry(
                task_id=task_id,
                step_id=step.id,
                tool_name=plan_step.tool_name,
                args=plan_step.args,
                capability_token=policy_result.token,
                context=context,
                ra=ra,
            )

        await _ws_broadcast(task_id, "step_completed" if result.success else "step_failed", {
            "step_id": step.id, "tool": plan_step.tool_name,
            "success": result.success,
        })

        return {
            "step": plan_step.step_id,
            "tool": plan_step.tool_name,
            "status": "completed" if result.success else "failed",
            "output": result.output,
            "artifacts": result.artifacts,
            "_raw_result": result,
        }, False, False

    async def _mark_task_awaiting_approval(self, task_id: str, results: list[dict[str, Any]], ra) -> None:
        """Move the task to a resumable non-terminal approval state."""
        task = await ra(TaskRepository.get_by_id, task_id, False)
        if task is not None and task.status == TaskStatus.EXECUTING:
            await ra(
                TaskRepository.atomic_status_transition,
                task_id,
                TaskStatus.EXECUTING,
                TaskStatus.AWAITING_APPROVAL,
            )
        elif task is not None and task.status != TaskStatus.AWAITING_APPROVAL:
            await ra(TaskRepository.update, task_id, TaskUpdate(status=TaskStatus.AWAITING_APPROVAL))
        await _ws_broadcast(task_id, "task_awaiting_approval", {
            "steps_completed": sum(1 for r in results if r.get("status") == "completed"),
        })

    async def resume_after_approval(
        self,
        *,
        task_id: str,
        approval_request_id: str,
        step: Any,
        plan: Plan,
        context: ExecutionContext,
        db: Any = None,
        approved: bool,
    ) -> dict[str, Any]:
        """Resume one approved step and continue the persisted plan.

        The already-created ``TaskStep`` is reused for the approved operation;
        only later plan steps create new rows.  This prevents a second copy of
        the approved effect and keeps the approval binding auditable.
        """
        ra = self._ra(db)
        results: list[dict[str, Any]] = []

        if not approved:
            await ra(
                TaskRepository.update_step,
                step.id,
                TaskStepUpdate(
                    status=StepStatus.REJECTED,
                    requires_approval=False,
                    error="approval rejected",
                ),
            )
            await ra(
                AuditRepository.create,
                AuditEventCreate(
                    task_id=task_id,
                    step_id=step.id,
                    event_type=AuditEventType.APPROVAL_REJECTED,
                    detail={"approval_request_id": approval_request_id},
                ),
            )
            result = {
                "step": step.step_order,
                "tool": step.tool_name,
                "status": "rejected",
                "reason": "approval rejected",
            }
            results.append(result)
            await self._finalize_task(task_id, results, True, ra=ra)
            return {"status": "rejected", "results": results, "success": False}

        if self._execution_orchestrator is None:
            raise RuntimeError("approval resume requires ExecutionOrchestrator")

        resumed = await self._execution_orchestrator.resume_after_approval_async(
            approval_request_id=approval_request_id,
            task_id=task_id,
            step_id=step.id,
            tool_name=step.tool_name,
            args=step.args or {},
            edition=context.edition,
            tenant_id=getattr(context, "tenant_id", "default") or "default",
            requester_principal_id=getattr(context, "principal_id", None) or "system",
            workspace_root=context.workspace_root,
            db=getattr(ra, "_db", None),
        )

        if resumed.status != "completed":
            await ra(
                TaskRepository.update_step,
                step.id,
                TaskStepUpdate(
                    status=StepStatus.REJECTED if resumed.status == "rejected" else StepStatus.FAILED,
                    requires_approval=False,
                    error=resumed.error,
                ),
            )
            await self._finalize_task(
                task_id,
                [{
                    "step": step.step_order,
                    "tool": step.tool_name,
                    "status": resumed.status,
                    "reason": resumed.error,
                }],
                True,
                ra=ra,
            )
            return {
                "status": resumed.status,
                "results": [{"step": step.step_order, "tool": step.tool_name, "status": resumed.status}],
                "success": False,
            }

        await ra(
            TaskRepository.update_step,
            step.id,
            TaskStepUpdate(
                status=StepStatus.COMPLETED,
                requires_approval=False,
                result=str(resumed.output) if resumed.output is not None else None,
                error=None,
            ),
        )
        await ra(
            AuditRepository.create,
            AuditEventCreate(
                task_id=task_id,
                step_id=step.id,
                event_type=AuditEventType.APPROVAL_GRANTED,
                detail={"approval_request_id": approval_request_id},
            ),
        )
        results.append({
            "step": step.step_order,
            "tool": step.tool_name,
            "status": "completed",
            "output": resumed.output,
            "artifacts": resumed.artifacts or [],
        })

        failed = False
        for plan_step in plan.steps:
            if plan_step.step_id <= step.step_order:
                continue
            step_result, should_fail, waiting = await self._execute_single_step(
                task_id, plan_step, context, ra,
            )
            results.append(step_result)
            if waiting:
                await self._mark_task_awaiting_approval(task_id, results, ra)
                return {
                    "status": "awaiting_approval",
                    "results": results,
                    "success": False,
                    "awaiting_approval": True,
                }
            if should_fail:
                failed = True
                break

        await self._finalize_task(task_id, results, failed, ra=ra)
        return {
            "status": "failed" if failed else "completed",
            "results": results,
            "success": not failed,
        }

    async def _finalize_task(
        self,
        task_id: str,
        results: list[dict[str, Any]],
        failed: bool,
        cancelled: bool = False,
        *,
        ra,
        plan_duration: float = 0.0,
    ) -> None:
        t = await ra(TaskRepository.get_by_id, task_id, False)
        notify_user = t.user_id if t and t.user_id else "default"

        if cancelled:
            logger.info("Task %s: execution cancelled (%d/%d steps completed)", task_id,
                        sum(1 for r in results if r["status"] == "completed"), len(results))
            await ra(TaskRepository.update, task_id, TaskUpdate(status=TaskStatus.CANCELLED))
            await _ws_broadcast(task_id, "task_cancelled", {
                "steps_completed": sum(1 for r in results if r["status"] == "completed"),
            })
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id,
                    event_type=AuditEventType.TASK_CANCELLED,
                    detail={"steps_completed": sum(1 for r in results if r["status"] == "completed")},
                )
            )
            await _notify(
                user_id=notify_user,
                type="task_cancelled",
                title="Task Cancelled",
                message=f"Task {task_id} has been cancelled.",
                data={"task_id": task_id},
            )
        elif failed:
            logger.info("Task %s: execution failed (%d/%d steps completed)", task_id,
                        sum(1 for r in results if r["status"] == "completed"), len(results))
            await ra(TaskRepository.update, task_id, TaskUpdate(status=TaskStatus.FAILED))
            await _ws_broadcast(task_id, "task_failed", {
                "steps_completed": sum(1 for r in results if r["status"] == "completed"),
            })
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id,
                    event_type=AuditEventType.TASK_FAILED,
                    detail={"steps_completed": sum(1 for r in results if r["status"] == "completed")},
                )
            )
            await _notify(
                user_id=notify_user,
                type="task_failed",
                title="Task Failed",
                message=f"Task {task_id} has failed.",
                data={"task_id": task_id},
            )
        else:
            logger.info("Task %s: execution completed successfully (%d steps)", task_id, len(results))
            await ra(TaskRepository.update, task_id, TaskUpdate(status=TaskStatus.COMPLETED))
            await _ws_broadcast(task_id, "task_completed", {
                "steps_completed": len(results),
            })
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id,
                    event_type=AuditEventType.TASK_COMPLETED,
                    detail={"steps_completed": len(results)},
                )
            )
            await _notify(
                user_id=notify_user,
                type="task_completed",
                title="Task Completed",
                message=f"Task {task_id} completed successfully.",
                data={"task_id": task_id},
            )

            # Record skill benchmark if skills were used
            if plan_duration > 0:
                try:
                    from packages.db.repositories.skill_repo import SkillRepository
                    runs = await ra(SkillRepository.get_runs_by_task, task_id)
                    if runs:
                        avg_without = await ra(
                            TaskRepository.get_avg_duration_without_skill,
                            "enterprise",
                        )
                        if avg_without:
                            for run in runs:
                                await ra(
                                    SkillRepository.update_run_benchmark,
                                    run.id,
                                    plan_duration,
                                    avg_without,
                                )
                except Exception as e:
                    logger.debug("Skill benchmark recording failed: %s", e)

    async def _execute_via_orchestrator(
        self,
        *,
        task_id: str,
        step_id: str,
        plan_step: Any,
        policy_result: Any | None,
        context: ExecutionContext,
        ra,
    ) -> Any:
        """Execute a step through ExecutionOrchestrator 鈫?ToolGateway.

        This is the P3.0 production path. Replaces the old tool_runner.run()
        direct call. The orchestrator handles grant/lease/effect/gateway
        internally.

        Retry policy: UNKNOWN_OUTCOME on non-idempotent effects 鈫?no retry
        (human reconciliation required). FAILED on idempotent 鈫?one retry.
        """
        from packages.db.models import ReceiptStatusDB

        # S14 fix: catch ALL exceptions (incl. LeaseConflictError) so a
        # lease/gateway failure maps to a failed step instead of escaping
        # to the background task where the task stays in EXECUTING forever.
        try:
            return await self._orchestrator_execute_with_retry(
                task_id=task_id, step_id=step_id,
                plan_step=plan_step, policy_result=policy_result,
                ra=ra, context=context,
            )
        except Exception as exc:
            logger.error(
                "Step %s (%s): orchestrator exception: %s",
                step_id, plan_step.tool_name, exc,
            )
            from packages.executor.tools.base import ToolResult as _TR
            return _TR(
                success=False,
                error=f"orchestrator error: {exc}",
                artifacts=[],
                status="failed",
            )

    async def _orchestrator_execute_with_retry(
        self,
        *,
        task_id: str,
        step_id: str,
        plan_step: Any,
        policy_result: Any | None,
        ra,
        context: ExecutionContext,
    ) -> Any:
        """Original orchestrator + retry logic (extracted for S14 wrapping)."""
        from packages.db.models import ReceiptStatusDB

        step_result = await self._orchestrator_execute(
                task_id=task_id, step_id=step_id,
                plan_step=plan_step, policy_result=policy_result,
                context=context, db=getattr(ra, "_db", None),
            )

        # WAIT_APPROVAL and DENY are terminal for this attempt, not transient
        # tool failures.  Retrying either would duplicate approval requests or
        # bypass the human decision boundary.
        if getattr(step_result, "status", None) in {"awaiting_approval", "rejected"}:
            from packages.executor.tools.base import ToolResult
            return ToolResult(
                success=False,
                output=step_result.output,
                error=step_result.error,
                artifacts=step_result.artifacts or [],
                status=step_result.status,
                approval_request_id=step_result.approval_request_id,
            )

        # Gateway failure 鈫?evaluate retry eligibility
        if not step_result.success:
            receipt = getattr(step_result, "receipt_status", None)
            effect_class = getattr(step_result, "effect_class", None)

            # UNKNOWN_OUTCOME on non-idempotent: NO auto-retry
            if receipt == ReceiptStatusDB.UNKNOWN and effect_class is not None:
                from packages.db.models import EffectClassDB
                if effect_class != EffectClassDB.READ_ONLY:
                    logger.error(
                        "Step %s (%s): UNKNOWN_OUTCOME on non-idempotent effect 鈥?"
                        "no auto-retry, requires human reconciliation",
                        step_id, plan_step.tool_name,
                    )
                    await ra(
                        AuditRepository.create, AuditEventCreate(
                            task_id=task_id, step_id=step_id,
                            event_type=AuditEventType.STEP_FAILED,
                            detail={
                                "tool_name": plan_step.tool_name,
                                "error": step_result.error,
                                "receipt_status": "UNKNOWN",
                                "retry_skipped": True,
                                "reason": "non-idempotent unknown outcome",
                            },
                        )
                    )
                    # Wrap as a ToolResult-compatible object for the caller
                    from packages.executor.tools.base import ToolResult
                    return ToolResult(
                        success=False,
                        error=f"UNKNOWN_OUTCOME: {step_result.error}",
                        artifacts=step_result.artifacts or [],
                        status="failed",
                    )

            # Deterministic FAILED or idempotent UNKNOWN: one retry via orchestrator
            logger.warning(
                "Step %s (%s) failed (receipt=%s), retrying once via orchestrator: %s",
                step_id, plan_step.tool_name,
                receipt, step_result.error,
            )
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id, step_id=step_id,
                    event_type=AuditEventType.STEP_FAILED,
                    detail={"tool_name": plan_step.tool_name, "error": step_result.error, "retry": True},
                )
            )

            step_result = await self._orchestrator_execute(
                task_id=task_id, step_id=step_id,
                plan_step=plan_step, policy_result=policy_result,
                context=context, db=getattr(ra, "_db", None),
            )

        # Convert StepExecutionResult to ToolResult-compatible for caller
        from packages.executor.tools.base import ToolResult
        return ToolResult(
            success=step_result.success,
            output=step_result.output or "",
            error=step_result.error,
            artifacts=step_result.artifacts or [],
            status=step_result.status,
            approval_request_id=step_result.approval_request_id,
        )

    async def _orchestrator_execute(
        self,
        *,
        task_id: str,
        step_id: str,
        plan_step: Any,
        policy_result: Any,
        context: ExecutionContext,
        db: Any = None,
    ) -> Any:
        """Single attempt through execution_orchestrator.execute_step_async()."""
        step_result = await self._execution_orchestrator.execute_step_async(
            task_id=task_id,
            step_id=step_id,
            tool_name=plan_step.tool_name,
            args=plan_step.args,
            edition=context.edition,
            tenant_id=getattr(context, "tenant_id", "default") or "default",
            requester_principal_id=getattr(context, "principal_id", None) or "system",
            workspace_root=context.workspace_root,
            db=db,
        )
        return step_result

    async def _execute_step_with_retry(
        self,
        task_id: str,
        step_id: str,
        tool_name: str,
        args: dict[str, Any],
        capability_token: str,
        context: ExecutionContext,
        *,
        ra,
    ) -> Any:
        """Execute a step with one retry on failure and timeout protection."""

        db = getattr(ra, "_db", None)
        result = await self._run_with_timeout(
            task_id, step_id, tool_name, args, capability_token, context, db=db,
        )

        if not result.success:
            logger.warning(
                "Step %s (%s) failed, retrying once: %s",
                step_id, tool_name, result.error,
            )
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id, step_id=step_id,
                    event_type=AuditEventType.STEP_FAILED,
                    detail={"tool_name": tool_name, "error": result.error, "retry": True},
                )
            )

            retry_step = await ra(
                TaskRepository.add_step, task_id, TaskStepCreate(
                    step_order=9000 + int(hashlib.sha256(str(step_id).encode()).hexdigest()[:3], 16) % 1000,  # S20: stable hash
                    tool_name=tool_name,
                    args=args,
                )
            )

            retry_policy = self.policy_engine.check(
                task_id=task_id,
                step_id=retry_step.id,
                tool_name=tool_name,
                args=args,
                edition=context.edition,
                tenant_id=getattr(context, "tenant_id", "default") or "default",
            )
            retry_token = retry_policy.token if retry_policy.allowed else capability_token

            result = await self._run_with_timeout(
                task_id, retry_step.id, tool_name, args, retry_token, context, db=db,
            )

            if result.success:
                logger.info("Step %s retry succeeded", step_id)
            else:
                logger.warning("Step %s retry also failed: %s", step_id, result.error)

        return result

    async def _run_with_timeout(
        self,
        task_id: str,
        step_id: str,
        tool_name: str,
        args: dict[str, Any],
        capability_token: str,
        context: ExecutionContext,
        db: Any = None,
    ) -> Any:
        """Execute a single tool run with timeout protection."""
        timeout = self._step_timeout or _get_step_timeout()
        try:
            return await asyncio.wait_for(
                self.tool_runner.run(
                    task_id=task_id,
                    step_id=step_id,
                    tool_name=tool_name,
                    args=args,
                    capability_token=capability_token,
                    context=context,
                    db=db,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            from packages.executor.tools.base import ToolResult
            logger.error(
                "Step %s (%s) timed out after %ds",
                step_id, tool_name, timeout,
            )
            return ToolResult(
                success=False,
                output="",
                error=f"Step timed out after {timeout}s",
                artifacts=[],
            )

    def _build_turn_diff(self, task_id: str, touched: list[str]) -> dict[str, Any] | None:
        """Diff touched files against their newest pre-write checkpoints."""
        try:
            import difflib
            import json as _json
            from pathlib import Path

            from packages.kernel.checkpoint import _slug, get_checkpoint_manager

            mgr = get_checkpoint_manager()
            files_out: list[dict[str, str]] = []
            for path in touched[:20]:
                entry: dict[str, str] = {"file": path, "diff": ""}
                old_text: str | None = None
                for ckpt in mgr.list_checkpoints(task_id):
                    manifest_p = (
                        mgr._base / _slug(task_id) / ckpt["id"] / "manifest.json"
                    )
                    try:
                        manifest = _json.loads(manifest_p.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    for f in manifest.get("files", []):
                        if f.get("original") == path:
                            stored = manifest_p.parent / "files" / f.get("stored", "")
                            try:
                                old_text = stored.read_text(encoding="utf-8", errors="replace")
                            except Exception:
                                old_text = None
                            break
                    if old_text is not None:
                        break
                p = Path(path)
                new_text = (
                    p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
                )
                if old_text is None and new_text is None:
                    continue
                if old_text is None:
                    entry["diff"] = "(new file)"
                elif new_text is None:
                    entry["diff"] = "(file deleted)"
                elif old_text == new_text:
                    entry["diff"] = "(unchanged)"
                else:
                    diff_lines = list(difflib.unified_diff(
                        old_text.splitlines(), new_text.splitlines(),
                        fromfile=f"a/{p.name}", tofile=f"b/{p.name}", lineterm="",
                    ))
                    entry["diff"] = "\n".join(diff_lines[:200])
                files_out.append(entry)
            if not files_out:
                return None
            return {"task_id": task_id, "files": files_out}
        except Exception:
            return None

    async def _verify_delivery(self, task_id: str, results: list[dict[str, Any]], ra) -> dict[str, Any] | None:
        """F2-11 (Hermes verify recipes): deterministic delivery self-check.
        Artifacts must exist and be non-empty; any 銆屽唴瀹瑰寘鍚?X / contains
        X銆?clause in the goal must appear in a text artifact. Failures emit
        system.warning 鈥?the task result itself is unchanged."""
        try:
            task = await ra(TaskRepository.get_by_id, task_id, False)
            goal = str(getattr(task, "goal", "") or "")
            artifacts: list[str] = []
            for r in results:
                for a in (r.get("artifacts") or []):
                    if isinstance(a, str) and a not in artifacts:
                        artifacts.append(a)
            if not artifacts:
                return None

            issues: list[str] = []
            from pathlib import Path

            for path in artifacts[:10]:
                p = Path(path)
                if not p.exists():
                    issues.append(f"artifact missing: {path}")
                elif p.stat().st_size == 0:
                    issues.append(f"artifact empty: {path}")

            # goal keyword containment: 「内容包含X」 / "contains X"
            import re as _re

            clauses = _re.findall(r"[内内容含包]{0,3}(?:包含|含有|contains)\s*[「\"']?([^」\"'，。,\s]{1,30})", goal)
            if clauses:
                combined = ""
                for path in artifacts[:10]:
                    p = Path(path)
                    if p.is_file() and p.suffix.lower() in (".txt", ".md", ".json", ".csv", ".html"):
                        try:
                            combined += p.read_text(encoding="utf-8", errors="replace")[:5000]
                        except Exception:
                            pass
                for kw in clauses[:3]:
                    if kw and kw not in combined:
                        issues.append(f"goal requires content '{kw}' 鈥?not found in artifacts")

            report = {
                "task_id": task_id, "artifacts": len(artifacts),
                "issues": issues, "passed": not issues,
            }
            if issues:
                logger.warning("Task %s delivery check FAILED: %s", task_id, issues)
                try:
                    from packages.kernel.event_bus import emit_warning, get_event_bus

                    emit_warning(
                        get_event_bus(), "default",
                        f"浠诲姟 {task_id[:8]}鈥?浜や粯鑷鏈€氳繃: {'; '.join(issues[:3])}",
                        task_id=task_id,
                    )
                except Exception:
                    pass
            else:
                logger.info("Task %s delivery check passed (%d artifacts)", task_id, len(artifacts))
            return report
        except Exception:
            logger.debug("delivery verify failed (non-critical)", exc_info=True)
            return None

    def _emit_steered(self, context: ExecutionContext, notes: list[str]) -> None:
        try:
            from packages.kernel.event_bus import Event, EventType, get_event_bus

            get_event_bus().emit(Event(
                type=EventType.TASK_STEERED,
                session_id=getattr(context, "principal_id", "") or "default",
                data={"notes": notes[-5:]},
            ))
        except Exception:
            pass

    async def _steering_replan(
        self,
        task_id: str,
        current_step: Any,
        notes: list[str],
        context: ExecutionContext,
        ra,
    ) -> Plan | None:
        """Re-plan the REDIRECTED goal after mid-execution user steering."""
        task = await ra(TaskRepository.get_by_id, task_id)
        if task is None:
            return None
        goal = (
            f"Original goal: {task.goal}\n"
            f"The user REDIRECTED this task mid-execution (before original "
            f"step {current_step.step_id}). New direction from the user:\n"
            + "\n".join(f"- {n}" for n in notes[-5:])
            + "\nGenerate a plan for the REDIRECTED goal only 鈥?do not redo "
              "steps that already completed."
        )
        try:
            logger.info("Steering re-plan for task %s", task_id)
            steered_plan = await self.planner.plan(goal=goal, edition=context.edition)
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id,
                    event_type=AuditEventType.PLAN_GENERATED,
                    detail={
                        "steps_count": len(steered_plan.steps),
                        "is_steering": True,
                        "notes": notes[-5:],
                    },
                )
            )
            return steered_plan
        except Exception as exc:
            logger.warning("Steering re-plan failed for task %s: %s", task_id, exc)
            return None

    # Tools whose args may write files; snapshot their targets before running.
    _WRITE_TOOL_HINTS = (
        "file.write", "file.edit", "write_markdown", "file_backup",
        "file_export", "doc_gen", "image_gen", "file.diff",
    )
    _WRITE_ARG_KEYS = (
        "output_path", "path", "file_path", "target_path", "dest",
        "destination", "filename",
    )

    def _checkpoint_write_step(self, task_id: str, plan_step: Any) -> None:
        """Best-effort pre-write snapshot (Hermes-style, transparent)."""
        try:
            tool = (plan_step.tool_name or "").lower()
            if not any(h in tool for h in self._WRITE_TOOL_HINTS):
                return
            args = plan_step.args or {}
            paths = [
                str(args[k]) for k in self._WRITE_ARG_KEYS
                if isinstance(args.get(k), str) and args.get(k)
            ]
            if not paths:
                return
            from packages.kernel.checkpoint import get_checkpoint_manager
            ckpt = get_checkpoint_manager().snapshot(
                task_id, f"pre step {plan_step.step_id} {plan_step.tool_name}", paths,
            )
            if ckpt:
                logger.debug(
                    "Task %s: checkpoint %s before %s",
                    task_id, ckpt, plan_step.tool_name,
                )
        except Exception:
            pass  # checkpoints are a safety net 鈥?never block the step

    async def _try_replan(
        self,
        task_id: str,
        failed_step: Any,
        error: str | None,
        context: ExecutionContext,
        ra,
        extra_context: str | None = None,
    ) -> Plan | None:
        """Attempt a bounded corrective re-plan from the failure point.

        The prompt asks for a SHORT corrective plan (not a full redo): after it
        succeeds, the original plan resumes, so re-doing already-completed
        steps would duplicate work.
        """
        if self.planner is None:
            return None

        task = await ra(TaskRepository.get_by_id, task_id)
        if task is None:
            return None

        replan_prompt = (
            f"Original goal: {task.goal}\n"
            f"Step '{failed_step.tool_name}' failed with error: {error}\n"
            f"Generate a SHORT corrective plan (1-3 steps) that works around "
            f"this failure. Do NOT redo steps that already succeeded 鈥?the "
            f"original plan continues after your corrective steps. Use a "
            f"different tool or approach than the failed one."
        )
        if extra_context:
            replan_prompt += f"\n\nFailure context and guidance:\n{extra_context}"

        try:
            logger.info("Attempting re-plan for task %s after step failure", task_id)
            recovery_plan = await self.planner.plan(
                goal=replan_prompt,
                edition=context.edition,
            )
            await ra(
                AuditRepository.create, AuditEventCreate(
                    task_id=task_id,
                    event_type=AuditEventType.PLAN_GENERATED,
                    detail={"steps_count": len(recovery_plan.steps), "is_recovery": True},
                )
            )
            return recovery_plan
        except Exception as exc:
            logger.warning("Re-planning failed for task %s: %s", task_id, exc)
            return None

    async def _execute_recovery_step(
        self,
        *,
        task_id: str,
        step: Any,
        plan_step: Any,
        policy_result: Any,
        context: ExecutionContext,
    ) -> Any:
        """Execute a recovery plan step via orchestrator when available."""
        if self._execution_orchestrator is not None:
            from packages.executor.tools.base import ToolResult
            step_result = await self._execution_orchestrator.execute_step_async(
                task_id=task_id,
                step_id=step.id,
                tool_name=plan_step.tool_name,
                args=plan_step.args,
                edition=context.edition,
                tenant_id=getattr(context, "tenant_id", "default"),
                workspace_root=context.workspace_root,
            )
            return ToolResult(
                success=step_result.success,
                output=step_result.output or "",
                error=step_result.error,
                artifacts=step_result.artifacts or [],
            )
        # Fallback to old path (dev/test only)
        return await self._run_with_timeout(
            task_id=task_id,
            step_id=step.id,
            tool_name=plan_step.tool_name,
            args=plan_step.args,
            capability_token=policy_result.token,
            context=context,
        )

    async def _execute_recovery(
        self,
        task_id: str,
        recovery_plan: Plan,
        context: ExecutionContext,
        ra,
    ) -> list[dict[str, Any]]:
        """Execute a recovery plan. Returns results list."""
        results = []

        for plan_step in recovery_plan.steps:
            step = await ra(
                TaskRepository.add_step, task_id, TaskStepCreate(
                    step_order=plan_step.step_id + 100,
                    tool_name=plan_step.tool_name,
                    args=plan_step.args,
                )
            )

            policy_result = self.policy_engine.check(
                task_id=task_id,
                step_id=step.id,
                tool_name=plan_step.tool_name,
                args=plan_step.args,
                edition=context.edition,
                tenant_id=getattr(context, "tenant_id", "default") or "default",
            )

            if not policy_result.allowed:
                await ra(
                    TaskRepository.update_step, step.id, TaskStepUpdate(
                        status=StepStatus.REJECTED,
                        error=policy_result.reason,
                    )
                )
                results.append({
                    "step": plan_step.step_id + 100,
                    "tool": plan_step.tool_name,
                    "status": "rejected",
                    "reason": policy_result.reason,
                })
                continue

            result = await self._execute_recovery_step(
                task_id=task_id,
                step=step,
                plan_step=plan_step,
                policy_result=policy_result,
                context=context,
            )

            results.append({
                "step": plan_step.step_id + 100,
                "tool": plan_step.tool_name,
                "status": "completed" if result.success else "failed",
                "output": result.output,
                "artifacts": result.artifacts,
                "is_recovery": True,
            })

        return results


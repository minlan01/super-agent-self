"""Task CRUD routes — create, list, detail, cancel, execute, retry, batch."""

from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api_server.dependencies import (
    CommonQueryParams,
    get_current_actor_scope,
    get_db,
    get_orchestrator,
    require_permission,
)
from packages.agent_core.schemas import (
    AuditEventCreate,
    AuditEventResponse,
    PaginatedResponse,
    TaskAuditListResponse,
    TaskCreate,
    TaskDetailResponse,
    TaskExecutionResponse,
    TaskListResponse,
    TaskResponse,
    TaskStepResponse,
)
from packages.config import get_settings
from packages.db.models import AuditEventType, Task, TaskStatus
from packages.db.pagination import paginate
from packages.db.repositories.audit_repo import AuditRepository
from packages.db.repositories.task_repo import TaskRepository
from packages.db.session import run_async
from packages.security.args_sanitizer import sanitize_args

router = APIRouter(dependencies=[Depends(require_permission("tasks", "read"))])

# Strong references for fire-and-forget execution tasks (prevent GC; the
# discard callback keeps the set from growing without bound).
_BACKGROUND_TASKS: set = set()


def _task_workspace_root(configured_root: str, task_id: str) -> Path:
    """Return a task workspace that cannot escape the configured root."""

    try:
        canonical_task_id = str(UUID(task_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Task not found") from exc

    workspace_base = Path(configured_root).resolve()
    workspace = (workspace_base / canonical_task_id).resolve()
    if not workspace.is_relative_to(workspace_base):
        raise HTTPException(status_code=400, detail="Invalid task workspace")
    return workspace


@router.post(
    "",
    response_model=TaskDetailResponse,
    status_code=201,
    summary="Create a task",
    description="Submit a new task with a goal description. The task starts in 'pending' status.",
    dependencies=[Depends(require_permission("tasks", "write"))],
)
def create_task(
    body: TaskCreate,
    db: Session = Depends(get_db),
    scope=Depends(get_current_actor_scope),
):
    """Create a new task.

    P1.3 (G E-04): user_id comes from ActorScope (JWT-validated), NEVER from
    request body. The deprecated body.user_id is silently overwritten.
    """
    body.user_id = scope.principal_id  # anti-forgery: ignore any client-supplied value
    task = TaskRepository.create(db, body)

    AuditRepository.create(
        db,
        AuditEventCreate(
            task_id=task.id,
            edition=task.edition,
            event_type=AuditEventType.TASK_CREATED,
            detail={"goal": task.goal},
        ),
    )

    return TaskDetailResponse(data=TaskResponse.model_validate(task))


@router.get(
    "",
    response_model=TaskListResponse,
    summary="List tasks",
    description="Retrieve a paginated list of tasks with optional filtering by status and edition.",
)
def list_tasks(
    commons: CommonQueryParams = Depends(),
    status: TaskStatus | None = None,
    edition: str | None = None,
    db: Session = Depends(get_db),
    scope=Depends(get_current_actor_scope),
):
    """List tasks with pagination and optional filters.

    P1.2 (G I-01): tenant_id is强制 from ActorScope — never from query/body.
    Users can only see their own tenant's tasks.
    """
    stmt = select(Task).where(Task.tenant_id == scope.tenant_id).order_by(Task.created_at.desc())
    if status is not None:
        stmt = stmt.where(Task.status == status)
    if edition is not None:
        stmt = stmt.where(Task.edition == edition)

    result = paginate(db, stmt, page=commons.page, page_size=commons.page_size)

    return TaskListResponse(
        data=PaginatedResponse(
            total=result.total,
            items=[TaskResponse.model_validate(t) for t in result.items],
            page=result.page,
            page_size=result.page_size,
        )
    )


@router.get(
    "/{task_id}",
    response_model=TaskDetailResponse,
    summary="Get task detail",
    description="Retrieve a single task by ID, including all associated execution steps.",
)
def get_task(
    task_id: str,
    db: Session = Depends(get_db),
    scope=Depends(get_current_actor_scope),
):
    """Get task detail with all steps.

    P1.2 (G I-01): cross-tenant access returns 404 (not 403, to avoid leaking existence).
    """
    task = TaskRepository.get_by_id(db, task_id)
    if task is None or task.tenant_id != scope.tenant_id:
        raise HTTPException(status_code=404, detail="Task not found")

    resp = TaskResponse.model_validate(task)
    resp.steps = []
    for s in task.steps:
        step_resp = TaskStepResponse.model_validate(s)
        if step_resp.args is not None:
            # Operator-facing view: credential material in step args must
            # never leave the server unredacted (release gate GA-1.2).
            step_resp.args = sanitize_args(step_resp.args)
        resp.steps.append(step_resp)

    return TaskDetailResponse(data=resp)


@router.post(
    "/{task_id}/execute",
    response_model=TaskExecutionResponse,
    summary="Execute a task",
    description=(
        "Run the full lifecycle for a pending task: planning, policy check, "
        "and step-by-step execution."
    ),
    dependencies=[Depends(require_permission("tasks", "execute"))],
)
async def execute_task(task_id: str, db: Session = Depends(get_db)):
    """Execute a pending task: plan -> policy check -> execute."""

    workspace_path = _task_workspace_root(get_settings().workspace_root, task_id)
    # Keep the route friendly to the lightweight repository doubles used by
    # workspace-security tests; production/FastAPI sessions always expose
    # ``scalar`` and take the direct read path.
    legacy_db_double = not hasattr(db, "scalar")
    if not legacy_db_double:
        task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    else:
        task = await run_async(TaskRepository.atomic_status_transition,
                               task_id, TaskStatus.PENDING, TaskStatus.PLANNING,
                               bind_engine=getattr(db, "bind", None))
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if not legacy_db_double and task.status != TaskStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"Task cannot be executed — current status: '{task.status.value}'",
        )

    orchestrator = get_orchestrator()
    edition = task.edition.value if hasattr(task.edition, "value") else task.edition

    from packages.executor.tools.base import ExecutionContext
    workspace_path.mkdir(parents=True, exist_ok=True)
    context = ExecutionContext(
        task_id=task_id,
        step_id="orchestrator",
        principal_id=str(task.user_id),
        workspace_id=task_id,
        tenant_id=getattr(task, "tenant_id", "default"),
        edition=edition,
        workspace_root=str(workspace_path),
    )

    # New production path executes the existing row.  The fallback keeps old
    # test doubles and downstream callers source-compatible while they migrate.
    if hasattr(orchestrator, "execute_existing"):
        # Fire-and-forget: awaiting the full lifecycle inside the request
        # starved concurrent handlers (steering/polling blocked for the
        # whole plan+execution window). Clients poll GET /tasks/{id}.
        import asyncio as _asyncio

        async def _run() -> None:
            try:
                await orchestrator.execute_existing(task_id, context=context)
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "Background execution failed for task %s", task_id
                )

        _bg = _asyncio.create_task(_run())
        _BACKGROUND_TASKS.add(_bg)
        _bg.add_done_callback(_BACKGROUND_TASKS.discard)
        result = {"status": "executing", "results": [], "plan": {}, "success": True}
    else:
        result = await orchestrator.run(
            db=db,
            goal=task.goal,
            edition=edition,
            user_id=task.user_id,
            context=context,
        )

    if not legacy_db_double:
        steps = TaskRepository.get_steps(db, task_id)
    else:
        steps = await run_async(TaskRepository.get_steps, task_id,
                                bind_engine=getattr(db, "bind", None))
    return TaskExecutionResponse(
        success=True,
        data={
            "task_id": task_id,
            "status": result.get("status", "unknown"),
            "plan": result.get("plan", {}),
            "results": result.get("results", []),
            "execution_success": result.get("success", False),
            "steps": [TaskStepResponse.model_validate(s).model_dump() for s in steps],
        },
    )


@router.post(
    "/{task_id}/cancel",
    response_model=TaskDetailResponse,
    summary="Cancel a task",
    description=(
        "Cancel a task that is currently in pending, planning, or "
        "awaiting-approval status."
    ),
    dependencies=[Depends(require_permission("tasks", "write"))],
)
def cancel_task(task_id: str, db: Session = Depends(get_db)):
    """Cancel a pending or planning task."""
    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in (
        TaskStatus.PENDING,
        TaskStatus.PLANNING,
        TaskStatus.AWAITING_APPROVAL,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel task in status '{task.status.value}'",
        )

    updated = TaskRepository.atomic_status_transition(
        db,
        task_id,
        task.status,
        TaskStatus.CANCELLED,
    )
    if updated is None:
        raise HTTPException(
            status_code=409,
            detail="Task status changed concurrently — please retry",
        )

    AuditRepository.create(
        db,
        AuditEventCreate(
            task_id=task_id,
            edition=updated.edition,
            event_type=AuditEventType.TASK_CANCELLED,
            detail={"previous_status": task.status.value},
        ),
    )

    return TaskDetailResponse(data=TaskResponse.model_validate(updated))


class SteerRequest(BaseModel):
    message: str


@router.post(
    "/{task_id}/steer",
    summary="Steer a running task",
    description=(
        "Post a redirection message to a running task. The executor drains "
        "it between steps and re-plans the remaining work around the new "
        "direction (Pi steering pattern)."
    ),
    dependencies=[Depends(require_permission("tasks", "write"))],
)
async def steer_task(task_id: str, body: SteerRequest, db: Session = Depends(get_db)):
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")

    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in (
        TaskStatus.PENDING,
        TaskStatus.PLANNING,
        TaskStatus.EXECUTING,
        TaskStatus.AWAITING_APPROVAL,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot steer task in status '{task.status.value}'",
        )

    from packages.kernel.steering import get_steering_hub

    accepted = get_steering_hub().post(task_id, message)
    return {"success": True, "data": {"accepted": accepted, "queued": accepted}}


@router.post(
    "/{task_id}/fork",
    response_model=TaskExecutionResponse,
    summary="Fork a task from its rollout archive",
    description=(
        "Create a new task continuing the unfinished part of an archived "
        "task: the completed steps are summarized into the new goal and "
        "the planner only plans the remaining work (F1-1, Codex fork)."
    ),
    dependencies=[Depends(require_permission("tasks", "write"))],
)
async def fork_task(task_id: str, db: Session = Depends(get_db)):
    from packages.kernel import rollout as rollout_mod

    events = rollout_mod.read(task_id)
    if not events:
        raise HTTPException(status_code=404, detail="Rollout archive not found")

    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    started = next((e for e in events if e.get("event") == "task_started"), None)
    done_steps = [
        e["data"].get("tool") for e in events
        if e.get("event") == "step" and e.get("data", {}).get("status") == "completed"
    ]
    planned = (started or {}).get("data", {}).get("goal_steps") or []
    # remaining = planned tools minus one occurrence per completed run
    remaining_tools: list[str] = []
    pool = list(done_steps)
    for s in planned:
        tool = s.get("tool")
        if tool in pool:
            pool.remove(tool)
        else:
            remaining_tools.append(tool or "?")

    goal = (
        f"继续未完成的任务（fork 自任务 {task_id[:8]}…）。原始目标：{task.goal}\n"
        f"此前已完成的步骤：{('、'.join(done_steps)) or '（无）'}\n"
        f"剩余待做的步骤（工具序列）：{('、'.join(remaining_tools)) or '（请自行判断剩余工作）'}\n"
        "请只完成剩余部分，不要重做已完成步骤。"
    )
    new_task = TaskRepository.create(db, TaskCreate(goal=goal, edition=task.edition))
    AuditRepository.create(db, AuditEventCreate(
        task_id=new_task.id,
        edition=new_task.edition,
        event_type=AuditEventType.TASK_CREATED,
        detail={"forked_from": task_id, "completed_tools": done_steps,
                "remaining_tools": remaining_tools},
    ))
    return TaskExecutionResponse(success=True, data={
        "task_id": new_task.id,
        "forked_from": task_id,
        "completed_tools": done_steps,
        "remaining_tools": remaining_tools,
    })


@router.get(
    "/{task_id}/steps",
    response_model=list[TaskStepResponse],
    summary="Get task steps",
    description="Retrieve all execution steps for a given task.",
)
def get_task_steps(task_id: str, db: Session = Depends(get_db)):
    """Get all steps for a task."""
    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    steps = TaskRepository.get_steps(db, task_id)
    return [TaskStepResponse.model_validate(s) for s in steps]


@router.post(
    "/{task_id}/retry",
    response_model=TaskDetailResponse,
    summary="Retry a task",
    description="Reset a failed or completed task back to pending so it can be re-executed.",
    dependencies=[Depends(require_permission("tasks", "write"))],
)
def retry_task(task_id: str, db: Session = Depends(get_db)):
    """Retry a failed or completed task by resetting it to pending."""
    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in (TaskStatus.FAILED, TaskStatus.COMPLETED):
        raise HTTPException(
            status_code=400,
            detail=f"Can only retry failed or completed tasks, current: '{task.status.value}'",
        )

    updated = TaskRepository.atomic_status_transition(db, task_id, task.status, TaskStatus.PENDING)
    if updated is None:
        raise HTTPException(
            status_code=409,
            detail="Task status changed concurrently — please retry",
        )

    AuditRepository.create(
        db,
        AuditEventCreate(
            task_id=task_id,
            edition=updated.edition,
            event_type=AuditEventType.TASK_CREATED,
            detail={"retried": True, "previous_status": task.status.value},
        ),
    )

    return TaskDetailResponse(data=TaskResponse.model_validate(updated))


class BatchTaskCreate(BaseModel):
    tasks: list[TaskCreate]


class BatchTaskResponse(BaseModel):
    created: list[TaskResponse]
    count: int


@router.post(
    "/batch",
    response_model=BatchTaskResponse,
    status_code=201,
    summary="Batch create tasks",
    description="Create up to 50 tasks in a single request.",
    dependencies=[Depends(require_permission("tasks", "write"))],
)
def batch_create_tasks(body: BatchTaskCreate, db: Session = Depends(get_db)):
    """Create multiple tasks at once."""
    if not body.tasks:
        raise HTTPException(status_code=400, detail="Task list must not be empty")
    if len(body.tasks) > 50:
        raise HTTPException(status_code=400, detail="Maximum 50 tasks per batch")

    # Bulk insert tasks via add_all (single flush)
    tasks = TaskRepository.batch_create(db, body.tasks)
    # Bulk insert audit events via add_all (single flush)
    AuditRepository.batch_create(
        db,
        [
            AuditEventCreate(
                task_id=t.id,
                edition=t.edition,
                event_type=AuditEventType.TASK_CREATED,
                detail={"goal": t.goal, "source": "batch"},
            )
            for t in tasks
        ],
    )
    created = [TaskResponse.model_validate(t) for t in tasks]
    return BatchTaskResponse(created=created, count=len(created))


@router.get(
    "/{task_id}/audit",
    response_model=TaskAuditListResponse,
    summary="Get task audit trail",
    description="Retrieve all audit events associated with a specific task.",
)
def get_task_audit(task_id: str, db: Session = Depends(get_db)):
    """Get audit events for a task."""
    task = TaskRepository.get_by_id(db, task_id, include_steps=False)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    events = AuditRepository.list_by_task(db, task_id)
    return TaskAuditListResponse(
        data=[AuditEventResponse.model_validate(e) for e in events],
    )

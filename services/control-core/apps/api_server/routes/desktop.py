"""Desktop Automation API — file system, windows, screenshots."""

import logging
import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api_server.dependencies import (
    get_current_actor_scope,
    get_db,
    get_execution_orchestrator,
    get_user_edition,
    require_permission,
)
from packages.agent_core.schemas import AuditEventCreate, TaskExecutionResponse
from packages.config import get_settings
from packages.db.models import ApprovalRequestStatus, AuditEventType
from packages.db.repositories.approval_request_repo import ApprovalRequestRepository
from packages.db.repositories.audit_repo import AuditRepository

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_READ_SIZE = 10 * 1024 * 1024  # 10 MB

_WRITE_RATE_WINDOW = 60
_WRITE_RATE_MAX = 20
_write_rate_store: dict[str, list[float]] = {}
_write_rate_lock = threading.Lock()
_write_rate_last_cleanup = 0.0
_WRITE_RATE_CLEANUP_INTERVAL = 300


def _check_write_rate(client_ip: str) -> None:
    global _write_rate_last_cleanup
    now = time.time()

    with _write_rate_lock:
        if now - _write_rate_last_cleanup > _WRITE_RATE_CLEANUP_INTERVAL:
            stale_keys = [
                key
                for key, values in _write_rate_store.items()
                if not values or now - values[-1] > _WRITE_RATE_WINDOW
            ]
            for k in stale_keys:
                del _write_rate_store[k]
            _write_rate_last_cleanup = now

        window = _write_rate_store.setdefault(client_ip, [])
        window[:] = [t for t in window if now - t < _WRITE_RATE_WINDOW]
        if len(window) >= _WRITE_RATE_MAX:
            raise HTTPException(status_code=429, detail="Too many write requests")
        window.append(now)


class FileSystemRequest(BaseModel):
    action: str = Field(..., pattern="^(list|read|write)$")
    path: str = Field(default=".", max_length=500)
    content: str | None = Field(default=None, max_length=100000)


class WindowRequest(BaseModel):
    action: str = Field(default="list", pattern="^(list|bind)$")
    window_id: str | None = Field(default=None, max_length=64)


@router.post(
    "/files",
    response_model=TaskExecutionResponse,
    dependencies=[Depends(require_permission("desktop", "write"))],
)
async def file_system_operation(body: FileSystemRequest, request: Request) -> dict[str, Any]:
    """File system operations within workspace."""
    from pathlib import Path

    from packages.config import get_settings

    if body.action == "write":
        _check_write_rate(request.client.host if request.client else "unknown")

    settings = get_settings()
    workspace = Path(settings.workspace_root).resolve()
    target = (workspace / body.path).resolve()

    if not target.is_relative_to(workspace):
        raise HTTPException(status_code=403, detail="Path outside workspace")

    if body.action == "list":
        if not target.is_dir():
            raise HTTPException(status_code=400, detail="Not a directory")
        entries = [
            {"name": item.name, "type": "dir" if item.is_dir() else "file",
             "size": item.stat().st_size if item.is_file() else None}
            for item in sorted(target.iterdir())
        ]
        return {"success": True, "data": {"path": body.path, "entries": entries}}

    elif body.action == "read":
        if not target.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        file_size = target.stat().st_size
        if file_size > _MAX_READ_SIZE:
            raise HTTPException(
                status_code=413,
                detail=f"File too large: {file_size} bytes (max {_MAX_READ_SIZE})",
            )
        content = target.read_text(encoding="utf-8", errors="replace")
        return {
            "success": True,
            "data": {"path": body.path, "content": content, "size": len(content)},
        }

    elif body.action == "write":
        if not body.content:
            raise HTTPException(status_code=400, detail="content required for write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body.content, encoding="utf-8")
        return {"success": True, "data": {"path": body.path, "written": len(body.content)}}


# Audit event per StepExecutionResult.status; awaiting_approval is recorded as
# POLICY_REJECTED (see _run_desktop_tool) and any other status as a failure.
_AUDIT_EVENT_BY_STATUS = {
    "completed": AuditEventType.STEP_COMPLETED,
    "rejected": AuditEventType.POLICY_REJECTED,
}

# The chain runs under synthetic ids, so nothing can ever resume the approval
# request it created; pending, it would sit in the approval panel forever.
_APPROVAL_UNRESUMABLE_DETAIL = (
    "desktop endpoints cannot resume an approval; the request was rejected"
)


async def _run_desktop_tool(
    *,
    orch,
    db: Session,
    scope,
    edition: str,
    tool_name: str,
    args: dict[str, Any],
    failure_detail: str,
) -> JSONResponse | dict[str, Any]:
    """Run one desktop tool through ExecutionOrchestrator (policy → grant → lease → invoke).

    The chain never records the caller, so the route writes the audit event
    itself. A failed tool or a policy rejection is answered with a normal
    response instead of an exception: the request-scoped session rolls back on
    an unhandled exception, which would drop the audit row with the effect and
    receipt rows.
    """
    # Synthetic ids: the chain reads neither tasks nor task_steps, and step_id
    # must fit the 36-char column.
    step_id = str(uuid.uuid4())
    task_id = f"desktop-ui:{uuid.uuid4()}"

    result = await orch.execute_step_async(
        task_id=task_id,
        step_id=step_id,
        tool_name=tool_name,
        args=args,
        edition=edition,
        tenant_id=scope.tenant_id,
        requester_principal_id=scope.principal_id,
        workspace_root=get_settings().workspace_root,
        db=db,
    )

    event_type = _AUDIT_EVENT_BY_STATUS.get(result.status, AuditEventType.STEP_FAILED)
    detail: dict[str, Any] = {
        "tool_name": tool_name,
        "source": "desktop-ui",
        "desktop_task_id": task_id,
        "args": args,
        "error": result.error,
        "approval_request_id": result.approval_request_id,
    }
    if result.status == "awaiting_approval":
        # Fail closed: an approval bound to a synthetic step can never be
        # resumed, so it is rejected here, in the same session.
        event_type = AuditEventType.POLICY_REJECTED
        detail["reason"] = _APPROVAL_UNRESUMABLE_DETAIL
        ApprovalRequestRepository.update_status(
            db, result.approval_request_id, ApprovalRequestStatus.REJECTED,
        )

    # audit_events.task_id is a foreign key to tasks and the synthetic id has
    # no task row, so it travels in detail. The savepoint keeps a failing audit
    # insert from rolling back the tool's effect and receipt rows.
    try:
        # With no earlier write, the savepoint is the outermost transaction; its
        # release commits the audit row early. Harmless for now: no later writes.
        with db.begin_nested():
            AuditRepository.create(db, AuditEventCreate(
                task_id=None, step_id=step_id, edition=edition,
                event_type=event_type,
                actor=scope.principal_id,
                detail=detail,
            ))
    except Exception:
        logger.exception("%s: audit event for step %s was not written", failure_detail, step_id)

    if result.status == "completed":
        return {"success": True, "data": result.output}
    if result.status == "rejected":
        return JSONResponse(status_code=403, content={"detail": result.error})
    if result.status == "awaiting_approval":
        return JSONResponse(status_code=403, content={"detail": _APPROVAL_UNRESUMABLE_DETAIL})
    logger.warning("%s: %s", failure_detail, result.error)
    return JSONResponse(status_code=500, content={"detail": failure_detail})


@router.post(
    "/windows",
    response_model=TaskExecutionResponse,
    dependencies=[Depends(require_permission("desktop", "read"))],
)
async def list_windows(
    body: WindowRequest,
    db: Session = Depends(get_db),
    scope=Depends(get_current_actor_scope),
    edition: str = Depends(get_user_edition),
    orch=Depends(get_execution_orchestrator),
) -> JSONResponse | dict[str, Any]:
    """List desktop windows."""
    return await _run_desktop_tool(
        orch=orch, db=db, scope=scope, edition=edition,
        tool_name="desktop.windows", args=body.model_dump(),
        failure_detail="Window list failed",
    )


@router.get(
    "/screenshot",
    response_model=TaskExecutionResponse,
    dependencies=[Depends(require_permission("desktop", "read"))],
)
async def take_screenshot(
    window_id: str | None = None,
    db: Session = Depends(get_db),
    scope=Depends(get_current_actor_scope),
    edition: str = Depends(get_user_edition),
    orch=Depends(get_execution_orchestrator),
) -> JSONResponse | dict[str, Any]:
    """Take a desktop screenshot."""
    return await _run_desktop_tool(
        orch=orch, db=db, scope=scope, edition=edition,
        tool_name="desktop.screenshot", args={"window_id": window_id},
        failure_detail="Screenshot failed",
    )

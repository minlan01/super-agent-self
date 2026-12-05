"""Gateway Approval API — high-risk step approval endpoints (P3.2).

These routes expose the P2.6 ApprovalService for the ToolGateway execution
chain.  They are separate from the legacy ``approvals`` router (which handles
skill marketplace approvals).

Endpoints:
  GET    /api/v1/gateway-approvals              List pending approval requests
  POST   /api/v1/gateway-approvals/{id}/vote    Cast a vote (approve/reject)
  POST   /api/v1/gateway-approvals/{id}/resolve Check quorum and resolve
  GET    /api/v1/gateway-approvals/{id}         Get request detail + votes

Security:
  - Voter identity comes from ActorScope (server-side JWT), never from
    request body (anti-forgery, spec §2.3).
  - Self-approval is rejected by ApprovalService (SelfApprovalError).
    Sole exception: the request's task is personal edition AND quorum == 1
    (see ``_allow_self_approval``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api_server.dependencies import get_current_actor_scope, get_db, get_orchestrator
from packages.approval.approval_service import (
    ApprovalService,
    DuplicateVoteError,
    SelfApprovalError,
)
from packages.auth.actor_scope import ActorScope
from packages.db.models import ApprovalRequestStatus, VoteDecision
from packages.security.args_sanitizer import sanitize_args

# S12/N-A2: module self-reference for the _resumed dedup set
import sys as _sys
gateway_approvals_module = _sys.modules[__name__]

router = APIRouter(tags=["gateway-approvals"])


def _approval_response(req, db: Session, tenant_id: str) -> ApprovalRequestResponse:
    """Build response incl. sanitized args snapshot from the bound TaskStep.

    Approvers must see what they are approving, but never credential
    material: args come from ``TaskStep.args`` through the shared
    fail-closed sanitizer.  A missing/cross-tenant step yields ``None``.
    """
    from packages.db.models import TaskStep

    resp = ApprovalRequestResponse.model_validate(req)
    step = db.get(TaskStep, req.step_run_id)
    if step is not None and step.tenant_id == tenant_id and step.args:
        resp.sanitized_args = sanitize_args(step.args)
    return resp


def _allow_self_approval(req, db: Session) -> bool:
    """Whether the requester may approve their own ``req`` (personal edition).

    Edition is taken from the request's step -> task: ``Task.edition`` is the
    runtime-authoritative value (same source routes/tasks.py hands to the
    orchestrator).  Requests whose step cannot be resolved to a TaskStep/Task
    row fail closed — there is no app-level config fallback, because the
    deployment's default edition must never widen an approval decision.
    ApprovalService still requires ``required_quorum == 1`` on top of this.
    """
    from packages.db.models import Edition, TaskStep

    if not req.step_run_id:
        # Fail closed before any DB access: a null step id can never resolve
        # to a Task, and Session.get(None) would emit a SAWarning.
        return False

    step = db.get(TaskStep, req.step_run_id)
    if step is None or step.task is None:
        return False

    return step.task.edition == Edition.PERSONAL


# ── Request/Response schemas ──────────────────────────────────────────────


class VoteRequest(BaseModel):
    """Body for casting a vote. Voter identity comes from ActorScope, NOT body."""
    decision: VoteDecision
    reason: str | None = Field(None, max_length=500)


class ApprovalRequestResponse(BaseModel):
    id: str
    step_run_id: str
    tool_name: str
    risk_level: str
    status: ApprovalRequestStatus
    requester_principal_id: str
    required_quorum: int
    resolution_id: str | None = None
    sanitized_args: dict[str, Any] | None = None

    class Config:
        from_attributes = True


class VoteItem(BaseModel):
    id: str
    voter_principal_id: str
    decision: VoteDecision
    reason: str | None = None
    voted_at: datetime | None = None

    class Config:
        from_attributes = True


class ApprovalDetailResponse(ApprovalRequestResponse):
    votes: list[VoteItem] = []


class VoteResponse(BaseModel):
    vote_id: str
    request_id: str
    decision: VoteDecision
    accepted: bool
    reason: str = ""


class ResolutionResponse(BaseModel):
    request_id: str
    status: ApprovalRequestStatus
    resolution_id: str | None
    reason: str = ""


class ApprovalListResponse(BaseModel):
    items: list[ApprovalRequestResponse]
    total: int


# ── Routes ────────────────────────────────────────────────────────────────


@router.get("", response_model=ApprovalListResponse)
def list_pending_approvals(
    status_filter: ApprovalRequestStatus | None = Query(
        ApprovalRequestStatus.PENDING, alias="status"
    ),
    db: Session = Depends(get_db),
    scope: ActorScope = Depends(get_current_actor_scope),
):
    """List approval requests for the current tenant."""
    from packages.db.repositories.approval_request_repo import (
        ApprovalRequestRepository,
    )

    if status_filter == ApprovalRequestStatus.PENDING:
        items = ApprovalRequestRepository.get_pending(
            db, tenant_id=scope.tenant_id,
        )
    else:
        # For non-pending, do a simple scan (production would add pagination).
        from sqlalchemy import select

        from packages.db.models import ApprovalRequestModel

        items = list(db.scalars(
            select(ApprovalRequestModel)
            .where(
                ApprovalRequestModel.tenant_id == scope.tenant_id,
                ApprovalRequestModel.status == status_filter,
            )
            .order_by(ApprovalRequestModel.created_at.desc())
            .limit(100)
        ))

    return ApprovalListResponse(
        items=[_approval_response(i, db, scope.tenant_id) for i in items],
        total=len(items),
    )


@router.get("/{request_id}", response_model=ApprovalDetailResponse)
def get_approval(
    request_id: str,
    db: Session = Depends(get_db),
    scope: ActorScope = Depends(get_current_actor_scope),
):
    """Get a single approval request by ID, incl. votes and sanitized args."""
    from packages.db.repositories.approval_request_repo import (
        ApprovalVoteRepository,
        ApprovalRequestRepository,
    )

    req = ApprovalRequestRepository.get_by_id(db, request_id)
    if req is None or req.tenant_id != scope.tenant_id:
        raise HTTPException(status_code=404, detail="Approval request not found")

    detail = ApprovalDetailResponse.model_validate(
        _approval_response(req, db, scope.tenant_id)
    )
    detail.votes = [
        VoteItem.model_validate(v)
        for v in ApprovalVoteRepository.get_by_request(db, request_id=request_id)
    ]
    return detail


@router.post("/{request_id}/vote", response_model=VoteResponse)
def cast_vote(
    request_id: str,
    body: VoteRequest,
    db: Session = Depends(get_db),
    scope: ActorScope = Depends(get_current_actor_scope),
):
    """Cast a vote on an approval request.

    Voter identity is taken from the ActorScope (JWT-derived), NOT from the
    request body.  This prevents identity forgery (spec §2.3 G E-04).
    """
    try:
        from packages.kernel.heartbeat import get_heartbeat_service

        get_heartbeat_service().note_user_activity()
    except Exception:
        import logging

        logging.getLogger(__name__).debug("heartbeat activity hook failed", exc_info=True)
    svc = ApprovalService(db)

    # Self-approval is only permitted for personal-edition tasks, and only
    # with quorum == 1 (that part ApprovalService enforces).
    from packages.db.repositories.approval_request_repo import (
        ApprovalRequestRepository,
    )
    req = ApprovalRequestRepository.get_by_id(db, request_id)
    if req is None or req.tenant_id != scope.tenant_id:
        raise HTTPException(status_code=404, detail="Approval request not found")
    allow_self_approval = req is not None and _allow_self_approval(req, db)

    try:
        result = svc.cast_vote(
            request_id=request_id,
            voter_principal_id=scope.principal_id,
            decision=body.decision,
            reason=body.reason,
            allow_self_approval=allow_self_approval,
        )
    except SelfApprovalError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except DuplicateVoteError as e:
        raise HTTPException(status_code=409, detail=str(e))

    if not result.accepted:
        raise HTTPException(status_code=409, detail=result.reason)

    db.commit()
    return VoteResponse(
        vote_id=result.vote_id,
        request_id=result.request_id,
        decision=result.decision,
        accepted=True,
    )


@router.post("/{request_id}/resolve", response_model=ResolutionResponse)
async def resolve_approval(
    request_id: str,
    always_allow: bool = False,
    db: Session = Depends(get_db),
    scope: ActorScope = Depends(get_current_actor_scope),
):
    """Check quorum and resolve an approval request.

    This is idempotent — calling it multiple times is safe.  If quorum is
    not yet reached, returns PENDING.  Once resolved, returns the final
    status and resolution_id (if APPROVED).

    ``always_allow=true`` (query param, sent when the user ticks "总是允许")
    persists an always-allow rule for the request's tool so future calls of
    that tool skip the approval prompt (Codex approve-and-remember).
    """
    svc = ApprovalService(db)

    # Verify tenant access.
    from packages.db.repositories.approval_request_repo import (
        ApprovalRequestRepository,
    )
    req = ApprovalRequestRepository.get_by_id(db, request_id)
    if req is None or req.tenant_id != scope.tenant_id:
        raise HTTPException(status_code=404, detail="Approval request not found")

    result = svc.resolve(request_id)
    db.commit()

    if result.status == ApprovalRequestStatus.APPROVED and always_allow:
        try:
            from packages.policy.allow_rules import add_rule

            tool_name = getattr(req, "tool_name", None)
            if tool_name:
                saved = add_rule(
                    tool_name,
                    reason=f"always-allow via gateway approval {request_id}",
                    tenant_id=req.tenant_id,
                    args_hash=req.normalized_args_hash,
                )
                if saved is None:
                    # NIT2: add_rule declines silently on duplicate/rule-cap —
                    # leave a trace instead of dropping the result unseen.
                    import logging as _logging

                    _logging.getLogger(__name__).info(
                        "always-allow rule not saved: %s",
                        f"tool={tool_name} request={request_id} "
                        "(rejected, duplicate, or rule limit reached)",
                    )
        except Exception:
            pass

    # Only task-bound gateway approvals trigger execution resumption.  The
    # legacy/API fixture approvals may intentionally have no TaskStep row.
    # S12: CAS guard — only the first resolve triggers resume; concurrent
    # calls see the step already transitioned and skip.
    # N-A2 fix: correct status enum (PENDING→EXECUTING), correct CAS values,
    # define logger, and don't pre-transition (resume_after_approval checks
    # for PENDING itself — we just track a resolved-set to prevent doubles).
    if result.status in (ApprovalRequestStatus.APPROVED, ApprovalRequestStatus.REJECTED):
        import logging as _logging

        _lg = _logging.getLogger(__name__)
        from packages.db.models import TaskStep, StepStatus as _SS
        step = db.get(TaskStep, req.step_run_id)
        if step is not None:
            # N-A2: CAS on PENDING→EXECUTING (the actual gateway flow uses
            # PENDING for awaiting-approval steps, and resume_after_approval
            # itself checks for PENDING status — so we DON'T pre-transition;
            # instead, use a module-level set to deduplicate concurrent calls)
            _RESUMED_REQUESTS: set = getattr(gateway_approvals_module, "_resumed", set())
            if request_id in _RESUMED_REQUESTS:
                _lg.info("resolve %s: already resumed, skipping", request_id[:8])
            else:
                _RESUMED_REQUESTS.add(request_id)
                gateway_approvals_module._resumed = _RESUMED_REQUESTS
                if len(_RESUMED_REQUESTS) > 500:
                    # keep the set bounded
                    gateway_approvals_module._resumed = set(list(_RESUMED_REQUESTS)[-250:])
                await get_orchestrator().resume_after_approval(request_id)

    return ResolutionResponse(
        request_id=result.request_id,
        status=result.status,
        resolution_id=result.resolution_id,
        reason=result.reason,
    )

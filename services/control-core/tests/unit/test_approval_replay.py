"""Approval replay hardening (A′6): one APPROVED request -> one grant.

An APPROVED request is CAS-consumed BEFORE its grant is issued; any later
resume finds a non-APPROVED status and fails closed.

1. TestSyncResumeSingleUse  — sync resume executes once; replay rejected;
   request row left in CONSUMED (asserted via an independent session).
2. TestAsyncResumeSingleUse — same contract for resume_after_approval_async.
3. TestConsumedVoteRefused  — cast_vote on a CONSUMED request is refused.
4. TestOtherStatusesFailClosed — PENDING/REJECTED/EXPIRED resume still rejected.
5. TestConsumeApprovedCAS   — consume_approved is a real CAS: second call
   loses; resume on a consumed request is rejected.
6. TestConsumedPersistsAfterLeaseFailure — tool execution fails after the
   grant exists: CONSUMED is still committed (independent connection).
7. TestIssueFailureKeepsApproval — owns_session resume (db=None): the
   grant issuer explodes -> cleanup rolls back, request stays APPROVED.
"""

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.approval.approval_service import ApprovalService
from packages.db.models import (
    ApprovalRequestModel,
    ApprovalRequestStatus,
    Base,
    VoteDecision,
)
from packages.db.session import Base as AppBase
from packages.executor.tools.base import ToolBase, ToolResult


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    AppBase.metadata.create_all(engine)
    return Session(engine)


def _reader_session(db: Session) -> Session:
    """Fresh session on the same engine: status assertions must be read
    through a session that did not produce the write."""
    return Session(db.get_bind())


@pytest.fixture(autouse=True)
def _isolated_sessionlocal(monkeypatch):
    """Bind the orchestrator's own SessionLocal fallback (owns_session path)
    to an in-memory engine so no test can ever touch the real sqlite file."""
    import packages.execution.orchestrator as orch_mod

    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    AppBase.metadata.create_all(engine)
    monkeypatch.setattr(orch_mod, "SessionLocal", lambda: Session(engine))


@pytest.fixture()
def db_session():
    session = _make_session()
    yield session
    session.close()


class FakeDeleteTool(ToolBase):
    name = "file.delete"
    description = "delete"
    category = "file"
    risk_level = "high"
    enabled = True

    def __init__(self):
        self.deleted = []

    async def execute(self, args, context):
        self.deleted.append(args.get("path"))
        return ToolResult(success=True, output="deleted")


def _build_orchestrator(db: Session, tools: dict):
    from packages.execution.effect_journal import EffectJournal
    from packages.execution.lease_manager import LeaseManager
    from packages.execution.orchestrator import ExecutionOrchestrator
    from packages.executor.tool_gateway import ToolGateway
    from packages.policy.capability_token import TokenIssuer
    from packages.policy.grant_issuer import GrantIssuer
    from packages.policy.policy_engine import PolicyEngine

    class SimpleRegistry:
        def __init__(self, tools_dict):
            self._tools = tools_dict

        def get_tool(self, name):
            t = self._tools.get(name)
            if t is None:
                return None

            class _Meta:
                pass

            m = _Meta()
            m.enabled = t.enabled
            m.risk_level = t.risk_level
            m.category = getattr(t, "category", "")
            m.name = t.name
            m.check_fn = getattr(t, "check_fn", None)
            return m

        def is_available_for_edition(self, name, edition):
            return name in self._tools

        def get_tool_instance(self, name, **kw):
            return self._tools.get(name)

    registry = SimpleRegistry(tools)
    policy_engine = PolicyEngine(
        registry, TokenIssuer("test-secret-key-for-testing-only"),
    )

    def _make_gateway(session):
        return ToolGateway(
            db=session,
            grant_issuer=GrantIssuer(session),
            lease_manager=LeaseManager(session),
            effect_journal=EffectJournal(session),
            tool_lookup=registry,
        )

    return ExecutionOrchestrator(
        policy_engine=policy_engine,
        tool_gateway_factory=_make_gateway,
    )


_ARGS = {"path": "/data/file.txt"}


def _suspend(db: Session, orch) -> str:
    suspended = orch.execute_step(
        task_id="task-1", step_id="step-1",
        tool_name="file.delete", args=_ARGS,
        edition="enterprise", tenant_id="t1",
        db=db,
    )
    assert suspended.status == "awaiting_approval"
    return suspended.approval_request_id


def _approve(db: Session, request_id: str) -> None:
    svc = ApprovalService(db)
    svc.cast_vote(
        request_id=request_id,
        voter_principal_id="approver-bob",
        decision=VoteDecision.APPROVE,
    )
    svc.resolve(request_id)


def _resume_sync(orch, request_id: str, db: Session):
    return orch.resume_after_approval(
        approval_request_id=request_id,
        task_id="task-1", step_id="step-1",
        tool_name="file.delete", args=_ARGS,
        edition="enterprise", tenant_id="t1",
        db=db,
    )


def _resume_async(orch, request_id: str, db: Session):
    return orch.resume_after_approval_async(
        approval_request_id=request_id,
        task_id="task-1", step_id="step-1",
        tool_name="file.delete", args=_ARGS,
        edition="enterprise", tenant_id="t1",
        db=db,
    )


# ── 1. sync replay ────────────────────────────────────────────────────────


class TestSyncResumeSingleUse:
    def test_first_completes_then_replay_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = _suspend(db_session, orch)
        _approve(db_session, request_id)

        first = _resume_sync(orch, request_id, db_session)
        assert first.status == "completed"
        reader = _reader_session(db_session)
        try:
            assert (
                reader.get(ApprovalRequestModel, request_id).status
                == ApprovalRequestStatus.CONSUMED
            )
        finally:
            reader.close()

        second = _resume_sync(orch, request_id, db_session)
        assert second.status == "rejected"
        assert "consumed" in second.error
        # Exactly one execution for one approval.
        assert len(tool.deleted) == 1


# ── 2. async replay ───────────────────────────────────────────────────────


class TestAsyncResumeSingleUse:
    def test_first_completes_then_replay_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = _suspend(db_session, orch)
        _approve(db_session, request_id)

        first = asyncio.run(_resume_async(orch, request_id, db_session))
        assert first.status == "completed"
        reader = _reader_session(db_session)
        try:
            assert (
                reader.get(ApprovalRequestModel, request_id).status
                == ApprovalRequestStatus.CONSUMED
            )
        finally:
            reader.close()

        second = asyncio.run(_resume_async(orch, request_id, db_session))
        assert second.status == "rejected"
        assert "consumed" in second.error
        assert len(tool.deleted) == 1


# ── 3. votes on a consumed request ────────────────────────────────────────


class TestConsumedVoteRefused:
    def test_cast_vote_rejected_on_consumed(self, db_session):
        orch = _build_orchestrator(db_session, {"file.delete": FakeDeleteTool()})
        request_id = _suspend(db_session, orch)
        _approve(db_session, request_id)
        assert _resume_sync(orch, request_id, db_session).status == "completed"

        svc = ApprovalService(db_session)
        vote = svc.cast_vote(
            request_id=request_id,
            voter_principal_id="approver-carol",
            decision=VoteDecision.APPROVE,
        )
        assert vote.accepted is False
        assert "consumed" in vote.reason

        # resolve() must not resurrect a terminal state either.
        res = svc.resolve(request_id)
        assert res.status == ApprovalRequestStatus.CONSUMED
        reader = _reader_session(db_session)
        try:
            assert (
                reader.get(ApprovalRequestModel, request_id).status
                == ApprovalRequestStatus.CONSUMED
            )
        finally:
            reader.close()


# ── 4. other statuses still fail closed (regression) ─────────────────────


class TestOtherStatusesFailClosed:
    @pytest.mark.parametrize("status", [
        ApprovalRequestStatus.PENDING,
        ApprovalRequestStatus.REJECTED,
        ApprovalRequestStatus.EXPIRED,
    ])
    def test_non_approved_resume_rejected(self, db_session, status):
        from packages.db.repositories.approval_request_repo import (
            ApprovalRequestRepository,
        )

        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = _suspend(db_session, orch)
        if status != ApprovalRequestStatus.PENDING:
            ApprovalRequestRepository.update_status(db_session, request_id, status)

        result = _resume_sync(orch, request_id, db_session)
        assert result.status == "rejected"
        assert len(tool.deleted) == 0


# ── 5. CAS consume: exactly one caller wins ──────────────────────────────


class TestConsumeApprovedCAS:
    def test_consume_approved_wins_exactly_once(self, db_session):
        from packages.db.repositories.approval_request_repo import (
            ApprovalRequestRepository,
        )

        orch = _build_orchestrator(db_session, {"file.delete": FakeDeleteTool()})
        request_id = _suspend(db_session, orch)
        _approve(db_session, request_id)
        db_session.commit()

        assert (
            ApprovalRequestRepository.consume_approved(db_session, request_id) is True
        )
        # A second consumer loses the race: 0 rows matched.
        assert (
            ApprovalRequestRepository.consume_approved(db_session, request_id) is False
        )

        reader = _reader_session(db_session)
        try:
            assert (
                reader.get(ApprovalRequestModel, request_id).status
                == ApprovalRequestStatus.CONSUMED
            )
        finally:
            reader.close()

    def test_resume_rejected_when_already_consumed(self, db_session):
        from packages.db.repositories.approval_request_repo import (
            ApprovalRequestRepository,
        )

        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = _suspend(db_session, orch)
        _approve(db_session, request_id)
        db_session.commit()
        assert ApprovalRequestRepository.consume_approved(db_session, request_id) is True

        result = _resume_sync(orch, request_id, db_session)
        assert result.status == "rejected"
        assert "consumed" in result.error
        assert len(tool.deleted) == 0


# ── 6. tool failure after issuance keeps CONSUMED committed ──────────────


class TestConsumedPersistsAfterLeaseFailure:
    """Regression for the transaction-boundary finding: the grant exists, then
    lease acquisition explodes -> the caller rolls back its session, but the
    CONSUMED mark must already be committed on its own."""

    @staticmethod
    def _setup(engine):
        db = Session(engine)
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db, {"file.delete": tool})
        request_id = _suspend(db, orch)
        _approve(db, request_id)
        db.commit()
        return db, tool, orch, request_id

    @staticmethod
    def _patch_lease(monkeypatch):
        from packages.execution.lease_manager import LeaseManager

        def _explode(*args, **kwargs):
            raise RuntimeError("lease acquire exploded")

        monkeypatch.setattr(LeaseManager, "acquire", _explode)

    def test_sync(self, tmp_path, monkeypatch):
        engine = create_engine(
            f"sqlite:///{(tmp_path / 'replay-sync.db')}", echo=False,
        )
        Base.metadata.create_all(engine)
        AppBase.metadata.create_all(engine)
        db, tool, orch, request_id = self._setup(engine)
        try:
            self._patch_lease(monkeypatch)
            with pytest.raises(RuntimeError):
                _resume_sync(orch, request_id, db)
            reader = Session(engine)
            try:
                assert (
                    reader.get(ApprovalRequestModel, request_id).status
                    == ApprovalRequestStatus.CONSUMED
                )
            finally:
                reader.close()
            assert len(tool.deleted) == 0
        finally:
            db.close()

    def test_async(self, tmp_path, monkeypatch):
        engine = create_engine(
            f"sqlite:///{(tmp_path / 'replay-async.db')}", echo=False,
        )
        Base.metadata.create_all(engine)
        AppBase.metadata.create_all(engine)
        db, tool, orch, request_id = self._setup(engine)
        try:
            self._patch_lease(monkeypatch)
            with pytest.raises(RuntimeError):
                asyncio.run(_resume_async(orch, request_id, db))
            reader = Session(engine)
            try:
                assert (
                    reader.get(ApprovalRequestModel, request_id).status
                    == ApprovalRequestStatus.CONSUMED
                )
            finally:
                reader.close()
            assert len(tool.deleted) == 0
        finally:
            db.close()


# ── 7. grant-issue failure on the owns_session path keeps APPROVED ───────


class TestIssueFailureKeepsApproval:
    """db=None (owns_session=True) + GrantIssuer.issue explodes: the cleanup
    must roll back the flushed CONSUMED mark instead of committing it, so an
    independent connection still reads APPROVED and the approval is retryable."""

    def test_sync_issue_failure_not_consumed(self, tmp_path, monkeypatch):
        import packages.execution.orchestrator as orch_mod
        from packages.policy.grant_issuer import GrantIssuer

        engine = create_engine(
            f"sqlite:///{(tmp_path / 'issue-fail.db')}", echo=False,
        )
        Base.metadata.create_all(engine)
        AppBase.metadata.create_all(engine)

        def _explode(*args, **kwargs):
            raise RuntimeError("grant issue exploded")

        monkeypatch.setattr(GrantIssuer, "issue", _explode)

        db = Session(engine)
        try:
            tool = FakeDeleteTool()
            orch = _build_orchestrator(db, {"file.delete": tool})
            request_id = _suspend(db, orch)
            _approve(db, request_id)
            db.commit()

            # owns_session path: point the orchestrator's own SessionLocal at
            # the same engine, then resume without passing a session.
            monkeypatch.setattr(
                orch_mod, "SessionLocal", lambda: Session(engine),
            )
            with pytest.raises(RuntimeError):
                orch.resume_after_approval(
                    approval_request_id=request_id,
                    task_id="task-1", step_id="step-1",
                    tool_name="file.delete", args=_ARGS,
                    edition="enterprise", tenant_id="t1",
                    db=None,
                )
            assert len(tool.deleted) == 0

            reader = Session(engine)
            try:
                assert (
                    reader.get(ApprovalRequestModel, request_id).status
                    == ApprovalRequestStatus.APPROVED
                )
            finally:
                reader.close()
        finally:
            db.close()

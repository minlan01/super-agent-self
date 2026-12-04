"""Tests for ToolGateway full grant-binding comparison (A′8).

Every binding dimension recorded at grant issue time must match what
invoke() presents; any mismatch fails closed with GRANT_BINDING_MISMATCH
before consume and before any adapter call.
"""

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.db.models import Base, EffectClassDB, ReceiptStatusDB
from packages.db.repositories.receipt_repo import ReceiptRepository
from packages.db.session import Base as AppBase
from packages.execution.effect_journal import EffectJournal
from packages.execution.lease_manager import LeaseManager
from packages.executor.tool_gateway import ToolGateway
from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.allow_rules import compute_args_hash
from packages.policy.grant_issuer import GrantIssuer

ARGS = {"path": "/workspace/test.txt"}
DIGEST = "d" * 64


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    AppBase.metadata.create_all(engine)
    session = Session(engine)
    yield session
    session.close()


class EchoTool(ToolBase):
    name = "file.read"
    description = "echo"
    category = "file"
    risk_level = "low"

    async def execute(self, args, context):
        return ToolResult(success=True, output="ok", artifacts=[])


def _setup(db: Session):
    """Wire gateway + managers; return (gw, gi, lm, ej)."""
    gi = GrantIssuer(db)
    lm = LeaseManager(db)
    ej = EffectJournal(db)
    gw = ToolGateway(
        db=db, grant_issuer=gi, lease_manager=lm, effect_journal=ej,
        tool_lookup={"file.read": EchoTool()}, worker_id="binding-test",
    )
    return gw, gi, lm, ej


def _issue(
    gi, *, args=ARGS, tool_name="file.read", risk="low", tenant="t1",
    step="s1", digest=DIGEST, resolution=None, with_tool_binding=True,
):
    scope = {"workspace_id": tenant}
    if with_tool_binding:
        scope["_tool_name"] = tool_name
    return gi.issue(
        tenant_id=tenant, step_run_id=step, tool_name=tool_name,
        bound_args_hash=compute_args_hash(args), risk_level=risk,
        resource_scope=scope, security_context_digest=digest,
        approval_resolution_id=resolution,
    )


def _invoke(
    gw, handle, lease, *, tool_name="file.read", args=ARGS, tenant="t1",
    step="s1", digest=DIGEST, risk=None, resolution=None,
    effect_class=EffectClassDB.READ_ONLY,
):
    ctx = ExecutionContext(task_id="task-1", step_id=step, tool_timeout=10)
    return asyncio.run(gw.invoke(
        handle=handle, lease_id=lease.lease_id,
        tool_name=tool_name, args=args, context=ctx,
        effect_class=effect_class, tenant_id=tenant,
        security_context_digest=digest,
        risk_level=risk, resolution_id=resolution,
    ))


def _assert_binding_rejected(db, result, field: str, tenant: str = "t1"):
    """Mismatch -> failed result + audited FAILED receipt naming the field."""
    assert result.success is False
    assert result.receipt_status == ReceiptStatusDB.FAILED
    assert field in result.error
    receipt = ReceiptRepository.get_by_effect(
        db, tenant_id=tenant, effect_id=result.effect_id,
    )
    assert receipt is not None
    assert receipt.error_code == "GRANT_BINDING_MISMATCH"
    assert field in receipt.error_message


class TestGrantBindingComparison:
    def test_all_bindings_match_succeeds(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi)
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(
            gw, issued.handle, lease,
            risk="low",
        )
        assert result.success is True
        assert result.tool_result is not None

    def test_tenant_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, tenant="t1")
        lease = lm.acquire(tenant_id="t2", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, tenant="t2", risk="low")
        # The rejected effect is audited under the grant's tenant — the
        # caller-presented tenant cannot redirect the FAILED row.
        _assert_binding_rejected(db_session, result, "tenant_id", tenant="t1")

    def test_step_run_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, step="s1")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s2")

        result = _invoke(gw, issued.handle, lease, step="s2", risk="low")
        _assert_binding_rejected(db_session, result, "step_run_id")

    def test_args_hash_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, args=ARGS)
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, args={"path": "/other"}, risk="low")
        _assert_binding_rejected(db_session, result, "bound_args_hash")

    def test_tool_name_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, tool_name="file.read")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        # Invoke under a different tool name -> binding mismatch (checked
        # before tool lookup, so the unregistered name never matters).
        result = _invoke(gw, issued.handle, lease, tool_name="file.delete", risk="low")
        _assert_binding_rejected(db_session, result, "tool_name")

    def test_tool_name_binding_key_missing_rejected(self, db_session):
        """Legacy in-flight grant (no "_tool_name" in resource_scope) -> reject."""
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, with_tool_binding=False)
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, risk="low")
        _assert_binding_rejected(db_session, result, "tool_name")

    def test_resolution_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, resolution="res-1")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        # Caller presents no resolution -> mismatch.
        result = _invoke(gw, issued.handle, lease)
        _assert_binding_rejected(db_session, result, "resolution_id")

        # Presenting the bound resolution passes.
        lease2 = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")
        ok = _invoke(gw, issued.handle, lease2, resolution="res-1")
        assert ok.success is True

    def test_security_digest_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, digest=DIGEST)
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, digest="e" * 64, risk="low")
        _assert_binding_rejected(db_session, result, "security_context_digest")

    def test_empty_grant_digest_skips_comparison(self, db_session):
        """Grant row with empty digest -> comparison skipped (legacy issue)."""
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, digest="")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, digest="", risk="low")
        assert result.success is True

    def test_risk_mismatch_rejected(self, db_session):
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, risk="low")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, risk="high")
        _assert_binding_rejected(db_session, result, "risk_level")

    def test_risk_level_none_skips_comparison(self, db_session):
        """Legacy callers without risk_level kwarg skip the risk check."""
        gw, gi, lm, _ = _setup(db_session)
        issued = _issue(gi, risk="low")
        lease = lm.acquire(tenant_id="t1", worker_id="w1", step_run_id="s1")

        result = _invoke(gw, issued.handle, lease, risk=None)
        assert result.success is True

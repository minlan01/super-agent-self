"""Fail-closed hardening tests for the approval gate (four fixes).

1. TestRequireApprovalLevels — policy config empty/invalid -> ["high"] fallback
2. TestSelfApprovalEdition   — self-approval only via task.edition == personal
3. TestSyncResumeBinding     — sync resume_after_approval binding checks (== async)
4. TestAllowRulesScoping     — always-allow rules bound to tenant + args_hash
5. TestTenantNoneSkipsAlwaysAllow — check(tenant_id=None) never matches a rule
6. TestExecutorPassesTenantId — legacy executor check() sites pass context tenant
"""

import json
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.db.models import Base, Edition, VoteDecision
from packages.db.session import Base as AppBase
from packages.executor.tools.base import ToolBase, ToolResult


def _make_session() -> Session:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    AppBase.metadata.create_all(engine)
    return Session(engine)


@pytest.fixture()
def db_session():
    session = _make_session()
    yield session
    session.close()


# ── 1. policy config fallback ─────────────────────────────────────────────


class TestRequireApprovalLevels:
    def _engine(self, tmp_path, name: str, policy: dict):
        from packages.policy.policy_engine import PolicyEngine

        cfg = tmp_path / name
        cfg.write_text(yaml.safe_dump({"policy": policy}), encoding="utf-8")
        return PolicyEngine(None, None, config_path=str(cfg))

    def test_empty_list_falls_back_to_high(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_empty.yaml", {"require_approval_risk_levels": []},
        )
        assert eng.require_approval_risk_levels == ["high"]

    def test_non_list_falls_back_to_high(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_bad.yaml", {"require_approval_risk_levels": "high"},
        )
        assert eng.require_approval_risk_levels == ["high"]

    def test_missing_key_defaults_to_high(self, tmp_path):
        eng = self._engine(tmp_path, "p_missing.yaml", {})
        assert eng.require_approval_risk_levels == ["high"]

    def test_valid_config_preserved(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_ok.yaml",
            {"require_approval_risk_levels": ["high", "medium"]},
        )
        assert eng.require_approval_risk_levels == ["high", "medium"]

    def test_null_element_falls_back_to_high(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_null.yaml", {"require_approval_risk_levels": [None]},
        )
        assert eng.require_approval_risk_levels == ["high"]

    def test_wrong_case_element_falls_back_to_high(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_case.yaml", {"require_approval_risk_levels": ["High"]},
        )
        assert eng.require_approval_risk_levels == ["high"]

    def test_nested_list_element_falls_back_to_high(self, tmp_path):
        eng = self._engine(
            tmp_path, "p_nested.yaml", {"require_approval_risk_levels": [["high"]]},
        )
        assert eng.require_approval_risk_levels == ["high"]


# ── 2. self-approval edition gate ─────────────────────────────────────────


class TestSelfApprovalEdition:
    @staticmethod
    def _req(step_run_id):
        return SimpleNamespace(step_run_id=step_run_id)

    def test_none_step_run_id_skips_db(self, db_session, monkeypatch):
        from unittest.mock import Mock

        from apps.api_server.routes.gateway_approvals import _allow_self_approval

        # db.get is patched to explode: the None guard must short-circuit
        # before any DB access, not merely return the same False.
        must_not_query = Mock(side_effect=RuntimeError("db.get must not be called"))
        monkeypatch.setattr(db_session, "get", must_not_query)

        assert _allow_self_approval(self._req(None), db_session) is False
        must_not_query.assert_not_called()

    def _step_for(self, db: Session, edition: Edition):
        from packages.agent_core.schemas import TaskCreate, TaskStepCreate
        from packages.db.repositories.task_repo import TaskRepository

        task = TaskRepository.create(db, TaskCreate(goal="g"))
        task.edition = edition
        step = TaskRepository.add_step(
            db, task.id,
            TaskStepCreate(step_order=1, tool_name="file.read", args={}),
        )
        db.commit()
        return step

    def test_missing_step_fails_closed(self, db_session):
        from apps.api_server.routes.gateway_approvals import _allow_self_approval

        assert _allow_self_approval(self._req("missing-step"), db_session) is False

    def test_personal_task_allows_self_approval(self, db_session):
        from apps.api_server.routes.gateway_approvals import _allow_self_approval

        step = self._step_for(db_session, Edition.PERSONAL)
        assert _allow_self_approval(self._req(step.id), db_session) is True

    def test_enterprise_task_denies_self_approval(self, db_session):
        from apps.api_server.routes.gateway_approvals import _allow_self_approval

        step = self._step_for(db_session, Edition.ENTERPRISE)
        assert _allow_self_approval(self._req(step.id), db_session) is False


# ── 3. sync resume binding checks ─────────────────────────────────────────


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


class TestSyncResumeBinding:
    ARGS = {"path": "/data/file.txt"}

    def _suspend(self, db: Session, orch) -> str:
        suspended = orch.execute_step(
            task_id="task-1", step_id="step-1",
            tool_name="file.delete", args=self.ARGS,
            edition="enterprise", tenant_id="t1",
            db=db,
        )
        assert suspended.status == "awaiting_approval"
        return suspended.approval_request_id

    def _approve(self, db: Session, request_id: str, decision=VoteDecision.APPROVE):
        from packages.approval.approval_service import ApprovalService

        svc = ApprovalService(db)
        svc.cast_vote(
            request_id=request_id,
            voter_principal_id="approver-bob",
            decision=decision,
        )
        svc.resolve(request_id)

    def _resume(self, orch, request_id: str, db: Session, **overrides):
        kwargs = dict(
            approval_request_id=request_id,
            task_id="task-1", step_id="step-1",
            tool_name="file.delete", args=self.ARGS,
            edition="enterprise", tenant_id="t1",
            db=db,
        )
        kwargs.update(overrides)
        return orch.resume_after_approval(**kwargs)

    def test_matching_binding_resumes(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id)

        result = self._resume(orch, request_id, db_session)

        assert result.status == "completed"
        assert "/data/file.txt" in tool.deleted

    def test_tenant_mismatch_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id)

        result = self._resume(orch, request_id, db_session, tenant_id="t2")

        assert result.status == "rejected"
        assert result.error == "approval request binding mismatch"
        assert tool.deleted == []

    def test_step_mismatch_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id)

        result = self._resume(orch, request_id, db_session, step_id="step-9")

        assert result.status == "rejected"
        assert result.error == "approval request binding mismatch"
        assert tool.deleted == []

    def test_tool_mismatch_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id)

        result = self._resume(orch, request_id, db_session, tool_name="file.read")

        assert result.status == "rejected"
        assert "tool binding changed" in result.error
        assert tool.deleted == []

    def test_args_mismatch_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id)

        result = self._resume(
            orch, request_id, db_session, args={"path": "/other.txt"},
        )

        assert result.status == "rejected"
        assert result.error == "approval arguments no longer match"
        assert tool.deleted == []

    def test_not_approved_rejected(self, db_session):
        tool = FakeDeleteTool()
        orch = _build_orchestrator(db_session, {"file.delete": tool})
        request_id = self._suspend(db_session, orch)
        self._approve(db_session, request_id, decision=VoteDecision.REJECT)

        result = self._resume(orch, request_id, db_session)

        assert result.status == "rejected"
        assert tool.deleted == []


# ── 4. always-allow rules scoping ─────────────────────────────────────────


class TestAllowRulesScoping:
    def _setup(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        from packages.policy.allow_rules import add_rule, compute_args_hash

        return add_rule, compute_args_hash

    def test_new_rule_is_tenant_and_args_bound(self, tmp_path, monkeypatch):
        add_rule, compute_args_hash = self._setup(tmp_path, monkeypatch)
        from packages.policy.allow_rules import is_always_allowed

        h = compute_args_hash({"path": "/data/f.txt"})
        assert add_rule("file.write", reason="r", tenant_id="t1", args_hash=h)

        assert is_always_allowed("file.write", tenant_id="t1", args_hash=h) is True
        assert is_always_allowed("file.write", tenant_id="t2", args_hash=h) is False
        assert is_always_allowed(
            "file.write", tenant_id="t1",
            args_hash=compute_args_hash({"path": "/other"}),
        ) is False

    def test_unbound_rule_refused(self, tmp_path, monkeypatch):
        add_rule, _ = self._setup(tmp_path, monkeypatch)
        from packages.policy.allow_rules import (
            compute_args_hash,
            is_always_allowed,
            list_rules,
        )

        assert add_rule("file.write", reason="r") is None
        assert add_rule("file.write", reason="r", tenant_id="t1") is None
        assert list_rules() == []
        assert is_always_allowed(
            "file.write", tenant_id="t1", args_hash=compute_args_hash({}),
        ) is False

    def test_legacy_rule_never_matches(self, tmp_path, monkeypatch):
        self._setup(tmp_path, monkeypatch)
        from packages.policy.allow_rules import (
            compute_args_hash,
            is_always_allowed,
        )

        rules_file = tmp_path / "policy_allow_rules.json"
        rules_file.write_text(
            json.dumps([{"tool": "file.write", "reason": "legacy"}]),
            encoding="utf-8",
        )

        assert is_always_allowed(
            "file.write", tenant_id="default", args_hash=compute_args_hash({}),
        ) is False
        assert is_always_allowed(
            "file.write", tenant_id="t1", args_hash=compute_args_hash({}),
        ) is False


# ── 5. check(tenant_id=None) never releases an approval ──────────────────


class TestTenantNoneSkipsAlwaysAllow:
    """tenant_id=None must never match a stored always-allow rule.

    Rules persisted via add_rule always carry a non-empty tenant_id (it is
    a precondition there), so the strict equality match in
    is_always_allowed fails for None — fail closed, no extra logic needed.
    """

    def test_none_tenant_ignores_matching_rule(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        from packages.policy.allow_rules import (
            add_rule,
            compute_args_hash,
            is_always_allowed,
        )
        from packages.policy.capability_token import TokenIssuer
        from packages.policy.policy_engine import PolicyEngine

        args = {"cmd": "deploy"}
        h = compute_args_hash(args)
        assert add_rule("sys.deploy", reason="r", tenant_id="default", args_hash=h)

        # Store level: a None tenant matches nothing, not even the rule
        # that would match its own tenant.
        assert is_always_allowed("sys.deploy", tenant_id=None, args_hash=h) is False

        meta = SimpleNamespace(
            name="sys.deploy", enabled=True, risk_level="medium",
            category="system", check_fn=None,
        )

        class _Reg:
            def get_tool(self, name):
                return meta if name == "sys.deploy" else None

            def is_available_for_edition(self, name, edition):
                return True

        cfg = tmp_path / "p_medium.yaml"
        cfg.write_text(
            yaml.safe_dump({"policy": {"require_approval_risk_levels": ["medium"]}}),
            encoding="utf-8",
        )
        eng = PolicyEngine(
            _Reg(), TokenIssuer("test-secret-key-for-testing-only"),
            config_path=str(cfg),
        )

        hit = eng.check(
            task_id="t", step_id="s", tool_name="sys.deploy",
            args=args, edition="enterprise", tenant_id="default",
        )
        assert hit.allowed is True
        assert hit.requires_approval is False

        miss = eng.check(
            task_id="t", step_id="s", tool_name="sys.deploy",
            args=args, edition="enterprise", tenant_id=None,
        )
        assert miss.allowed is False
        assert miss.requires_approval is True


# ── 6. legacy executor check() sites pass the context tenant (W1) ────────


class _CaptureEngine:
    """Minimal PolicyEngine stand-in that records check() kwargs."""

    def __init__(self):
        self.calls: list[dict] = []

    def check(self, **kwargs):
        from packages.policy.policy_engine import PolicyResult

        self.calls.append(kwargs)
        # requires_approval=False -> caller takes the plain-deny branch, so
        # no further execution machinery is needed in these tests.
        return PolicyResult(allowed=False, reason="captured", requires_approval=False)


def _bare_executor(policy_engine: _CaptureEngine):
    from packages.executor.executor_service import ExecutorService

    svc = ExecutorService.__new__(ExecutorService)
    svc.policy_engine = policy_engine
    svc._execution_orchestrator = None  # force the legacy policy branch
    return svc


async def _ra_stub(*_a, **_kw):
    return SimpleNamespace(id="stub-step-1")


class TestExecutorPassesTenantId:
    """The three legacy executor check() sites must pass context.tenant_id."""

    def _context(self):
        from packages.executor.tools.base import ExecutionContext

        return ExecutionContext(task_id="t-1", step_id="s-1", tenant_id="t-ent")

    def _plan_step(self):
        return SimpleNamespace(step_id=1, tool_name="file.read", args={"path": "x"})

    @staticmethod
    def _assert_tenant(engine: _CaptureEngine, expected: str = "t-ent") -> None:
        assert engine.calls, "policy check was not invoked"
        assert all(c["tenant_id"] == expected for c in engine.calls)

    def test_single_step_passes_tenant(self):
        import asyncio

        eng = _CaptureEngine()
        svc = _bare_executor(eng)
        result, _failed, _ = asyncio.run(
            svc._execute_single_step("t-1", self._plan_step(), self._context(), _ra_stub)
        )
        assert result["status"] == "rejected"
        self._assert_tenant(eng)

    def test_step_retry_passes_tenant(self):
        import asyncio

        from packages.executor.tools.base import ToolResult

        eng = _CaptureEngine()
        svc = _bare_executor(eng)

        async def _always_fail(*_a, **_kw):
            return ToolResult(success=False, error="boom")

        svc._run_with_timeout = _always_fail
        asyncio.run(
            svc._execute_step_with_retry(
                task_id="t-1", step_id="s-1", tool_name="file.read",
                args={"path": "x"}, capability_token="tok",
                context=self._context(), ra=_ra_stub,
            )
        )
        self._assert_tenant(eng)

    def test_recovery_passes_tenant(self):
        import asyncio

        eng = _CaptureEngine()
        svc = _bare_executor(eng)
        recovery_plan = SimpleNamespace(steps=[self._plan_step()])
        results = asyncio.run(
            svc._execute_recovery("t-1", recovery_plan, self._context(), _ra_stub)
        )
        assert results[0]["status"] == "rejected"
        self._assert_tenant(eng)


# ── 7. break_glass key_id no longer bypasses the approval gate ────────────


class TestBreakGlassRemoved:
    """The break_glass key_id exemption is deleted: a high-risk grant with
    key_id="break_glass" and no approval_resolution_id fails closed with
    ValueError, same as any other key_id."""

    def test_break_glass_key_id_does_not_bypass(self, db_session):
        from packages.policy.grant_issuer import GrantIssuer

        gi = GrantIssuer(db_session)
        with pytest.raises(ValueError, match="approval_resolution_id"):
            gi.issue(
                tenant_id="t1", step_run_id="s1", tool_name="file.delete",
                bound_args_hash="a" * 64, risk_level="high",
                resource_scope={}, security_context_digest="b" * 64,
                key_id="break_glass", approval_resolution_id=None,
            )


# ── 8. an always-allow rule never clears a high/critical checkpoint ──────


class _RecordingIssuer:
    """Token-issuer stand-in that records every issue() call."""

    def __init__(self):
        self.issued: list[str] = []

    def issue(self, task_id, step_id, tool_name, args):
        self.issued.append(tool_name)
        return "token"


class TestAlwaysAllowNeverCoversHighRisk:
    """A stored "always allow" rule clears the prompt below high risk only.
    high/critical stay a human checkpoint: the cache cannot satisfy it."""

    ARGS = {"cmd": "deploy"}

    def _engine(self, tmp_path, monkeypatch, risk_level: str):
        # Rules store isolated like TestAllowRulesScoping._setup — nothing is
        # read from or written to the real data directory.
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        from packages.policy.allow_rules import add_rule, compute_args_hash
        from packages.policy.policy_engine import PolicyEngine

        tool_name = f"sys.{risk_level}_probe"
        meta = SimpleNamespace(
            name=tool_name, enabled=True, risk_level=risk_level,
            category="system", check_fn=None,
        )

        class _Reg:
            def get_tool(self, name):
                return meta if name == tool_name else None

            def is_available_for_edition(self, name, edition):
                return True

        cfg = tmp_path / f"p_{risk_level}.yaml"
        cfg.write_text(
            yaml.safe_dump({"policy": {
                # critical must pass the risk ceiling to reach the approval decision
                "max_allowed_risk": "critical",
                "require_approval_risk_levels": ["medium", "high", "critical"],
            }}),
            encoding="utf-8",
        )
        assert add_rule(
            tool_name, reason="always", tenant_id="default",
            args_hash=compute_args_hash(self.ARGS),
        )
        issuer = _RecordingIssuer()
        engine = PolicyEngine(_Reg(), issuer, config_path=str(cfg))
        return engine, issuer, tool_name

    def _check(self, engine, tool_name):
        return engine.check(
            task_id="t", step_id="s", tool_name=tool_name,
            args=self.ARGS, edition="enterprise", tenant_id="default",
        )

    @pytest.mark.parametrize("risk_level", ["high", "critical"])
    def test_matching_rule_still_requires_approval(self, tmp_path, monkeypatch, risk_level):
        from packages.policy.allow_rules import compute_args_hash, is_always_allowed

        engine, issuer, tool_name = self._engine(tmp_path, monkeypatch, risk_level)
        # The rule is stored and matches this exact call.
        assert is_always_allowed(
            tool_name, tenant_id="default", args_hash=compute_args_hash(self.ARGS),
        ) is True

        result = self._check(engine, tool_name)

        assert result.allowed is False
        assert result.requires_approval is True
        assert result.risk_level == risk_level
        assert issuer.issued == []

    def test_matching_rule_clears_the_prompt_below_high(self, tmp_path, monkeypatch):
        engine, issuer, tool_name = self._engine(tmp_path, monkeypatch, "medium")

        result = self._check(engine, tool_name)

        assert result.allowed is True
        assert result.requires_approval is False
        assert issuer.issued == [tool_name]

    @pytest.mark.parametrize("broken", ["compute_args_hash", "is_always_allowed"])
    def test_failing_rule_lookup_fails_closed(self, tmp_path, monkeypatch, broken):
        import packages.policy.allow_rules as allow_rules

        engine, issuer, tool_name = self._engine(tmp_path, monkeypatch, "medium")

        def _boom(*args, **kwargs):
            raise RuntimeError("rules store unreadable")

        monkeypatch.setattr(allow_rules, broken, _boom)
        result = self._check(engine, tool_name)

        assert result.allowed is False
        assert result.requires_approval is True
        assert issuer.issued == []

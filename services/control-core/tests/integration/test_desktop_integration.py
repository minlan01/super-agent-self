"""Integration tests for Desktop Automation API routes."""

import os
import pytest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from packages.db.models import AuditEvent, AuditEventType, Base, EffectRecordModel
from packages.db.repositories.rbac_repo import RBACRepository
from packages.db.repositories.auth_repo import AuthRepository
from packages.auth.auth_service import create_access_token
from packages.config import clear_settings_cache
from packages.execution.orchestrator import StepExecutionResult


@pytest.fixture
def app_and_client():
    """Create a test app with RBAC enabled and REQUIRE_AUTH=true."""
    _prev_require_auth = os.environ.get("REQUIRE_AUTH")
    os.environ["REQUIRE_AUTH"] = "1"
    clear_settings_cache()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    # Production enforces foreign keys per connection (packages/db/session.py);
    # a bad audit_events.task_id has to fail here too, not only in production.
    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    db = Session(engine)

    # Seed RBAC
    RBACRepository.seed_default_roles_and_permissions(db)
    db.commit()

    from packages.db.session import get_db
    from apps.api_server.main import app

    def _override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    client = TestClient(app)
    yield client, db

    app.dependency_overrides.clear()
    db.close()
    if _prev_require_auth is not None:
        os.environ["REQUIRE_AUTH"] = _prev_require_auth
    else:
        os.environ.pop("REQUIRE_AUTH", None)


@pytest.fixture
def admin_token(app_and_client):
    """Create an admin user and return a valid auth token."""
    client, db = app_and_client
    user = AuthRepository.create_user(db, username="admin", password="admin123")
    user.role = "admin"
    db.commit()

    # Assign admin role via RBAC
    admin_role = RBACRepository.get_role_by_name(db, "admin")
    if admin_role:
        RBACRepository.assign_role_to_user(db, user_id=user.id, role_id=admin_role.id)
        db.commit()

    return create_access_token({"sub": user.id, "username": user.username})


@pytest.fixture(autouse=True)
def _restore_sub_agent_runner():
    """The real-chain tests build the orchestrator singleton, which registers a
    process-global sub-agent runner (packages.agent_core.sub_agent). Tests in
    other files rely on "no runner configured"; leave the global as found."""
    from packages.agent_core import sub_agent

    before = sub_agent._runner_instance
    yield
    sub_agent.set_sub_agent_runner(before)


def _assert_no_fk_violations(db: Session) -> None:
    """PRAGMA foreign_key_check lists one row per violated foreign key."""
    assert db.execute(text("PRAGMA foreign_key_check")).all() == []


class TestDesktopAuth:
    def test_files_requires_auth(self, app_and_client):
        client, _ = app_and_client
        resp = client.post("/api/v1/desktop/files", json={"action": "list", "path": "."})
        assert resp.status_code in (401, 403)

    def test_windows_requires_auth(self, app_and_client):
        client, _ = app_and_client
        resp = client.post("/api/v1/desktop/windows", json={"action": "list"})
        assert resp.status_code in (401, 403)

    def test_screenshot_requires_auth(self, app_and_client):
        client, _ = app_and_client
        resp = client.get("/api/v1/desktop/screenshot")
        assert resp.status_code in (401, 403)


class TestDesktopFilesAPI:
    def test_list_files(self, app_and_client, admin_token, tmp_path):
        client, _ = app_and_client
        # Create test files
        (tmp_path / "test.txt").write_text("hello")

        with patch("packages.config.get_settings") as mock_gs:
            mock_gs.return_value = type("S", (), {"workspace_root": str(tmp_path)})()
            resp = client.post(
                "/api/v1/desktop/files",
                json={"action": "list", "path": "."},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True

    def test_path_traversal_blocked(self, app_and_client, admin_token, tmp_path):
        client, _ = app_and_client

        with patch("packages.config.get_settings") as mock_gs:
            mock_gs.return_value = type("S", (), {"workspace_root": str(tmp_path)})()
            resp = client.post(
                "/api/v1/desktop/files",
                json={"action": "read", "path": "../../etc/passwd"},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        assert resp.status_code == 403


class TestDesktopWindowsAPI:
    @pytest.mark.skipif(
        __import__("sys").platform != "win32",
        reason="window_provider is Windows-only; stub fails closed elsewhere (correct)",
    )
    def test_list_windows(self, app_and_client, admin_token):
        client, db = app_and_client
        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "windows" in data["data"]

        # The route's own audit row: the synthetic task id has no task row.
        events = [
            e for e in db.query(AuditEvent).all()
            if (e.detail or {}).get("source") == "desktop-ui"
        ]
        assert [e.event_type for e in events] == [AuditEventType.STEP_COMPLETED]
        assert events[0].task_id is None
        assert events[0].detail["desktop_task_id"].startswith("desktop-ui:")
        _assert_no_fk_violations(db)

    @pytest.mark.skipif(
        __import__("sys").platform != "win32",
        reason="window_provider is Windows-only; stub fails closed elsewhere (correct)",
    )
    def test_audit_write_failure_keeps_tool_result(self, app_and_client, admin_token, monkeypatch):
        """A failed audit insert drops the audit row alone: the savepoint in
        _run_desktop_tool keeps the tool's response and its effect record.

        The failure is a real one: audit_events.task_id points at a task row
        that does not exist, so the INSERT fails at flush inside the savepoint,
        not before the savepoint is reached."""

        from packages.db.repositories.audit_repo import AuditRepository

        class _BrokenAuditRepo:
            @staticmethod
            def create(db, event):
                broken = event.model_copy(update={"task_id": "no-such-task"})
                return AuditRepository.create(db, broken)

        # Replace the name in the route module only; the repository class itself is untouched.
        monkeypatch.setattr("apps.api_server.routes.desktop.AuditRepository", _BrokenAuditRepo)
        client, db = app_and_client
        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        events = [
            e for e in db.query(AuditEvent).all()
            if (e.detail or {}).get("source") == "desktop-ui"
        ]
        assert events == []

        # Fresh in-memory DB: the only effect row is this call's.
        effects = (
            db.query(EffectRecordModel)
            .filter(EffectRecordModel.tool_name == "desktop.windows")
            .all()
        )
        assert len(effects) == 1

    def test_list_windows_fails_closed_off_windows(self, app_and_client, admin_token):
        """Off Windows the stub provider must NOT return success (P0.2:
        no silent fallback) — the route reports capability unavailability."""
        import sys

        if sys.platform == "win32":
            pytest.skip("fail-closed semantics only observable off Windows")

        client, db = app_and_client
        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code != 200, (
            "stub window_provider must fail closed, not fabricate a window list"
        )
        _assert_no_fk_violations(db)


class _StubOrchestrator:
    """Stands in for the real ExecutionOrchestrator: returns a preset result, records the call."""

    def __init__(self, make_result):
        self._make_result = make_result
        self.calls = []

    async def execute_step_async(self, **kwargs):
        self.calls.append(kwargs)
        return self._make_result(kwargs)


class TestDesktopOrchestratorRouting:
    """Both tool endpoints run through ExecutionOrchestrator and write their own audit event."""

    def test_policy_rejection_returns_403_and_audits(self, app_and_client, admin_token):
        from apps.api_server.dependencies import get_execution_orchestrator
        from apps.api_server.main import app

        client, db = app_and_client
        stub = _StubOrchestrator(lambda kw: StepExecutionResult(
            step_id=kw["step_id"], tool_name=kw["tool_name"],
            status="rejected", error="policy denied",
        ))
        app.dependency_overrides[get_execution_orchestrator] = lambda: stub

        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 403
        assert resp.json()["detail"] == "policy denied"
        assert stub.calls[0]["tool_name"] == "desktop.windows"

        events = db.query(AuditEvent).filter(AuditEvent.step_id == stub.calls[0]["step_id"]).all()
        assert [e.event_type for e in events] == [AuditEventType.POLICY_REJECTED]

    def test_awaiting_approval_is_rejected_with_403(self, app_and_client, admin_token):
        """A pending request bound to a synthetic step can never be resumed, so
        the route rejects it instead of leaving it in the approval panel."""
        from apps.api_server.dependencies import get_execution_orchestrator
        from apps.api_server.main import app
        from packages.approval.approval_service import ApprovalService
        from packages.db.models import ApprovalRequestStatus
        from packages.db.repositories.approval_request_repo import ApprovalRequestRepository

        client, db = app_and_client

        def _suspend(kw):
            # Same as the real chain's WAIT_APPROVAL branch: a pending request.
            request = ApprovalService(db).create_request(
                tenant_id=kw["tenant_id"], step_run_id=kw["step_id"], tool_name=kw["tool_name"],
                normalized_args_hash="args-hash", risk_level="high", resource_scope={},
                policy_digest="digest", security_context_digest="digest",
                requester_principal_id=kw["requester_principal_id"],
            )
            return StepExecutionResult(
                step_id=kw["step_id"], tool_name=kw["tool_name"],
                status="awaiting_approval", approval_request_id=request.request_id,
                error="needs approval",
            )

        stub = _StubOrchestrator(_suspend)
        app.dependency_overrides[get_execution_orchestrator] = lambda: stub

        resp = client.get(
            "/api/v1/desktop/screenshot",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]
        assert "approval_request_id" not in body
        assert stub.calls[0]["tool_name"] == "desktop.screenshot"

        events = db.query(AuditEvent).filter(AuditEvent.step_id == stub.calls[0]["step_id"]).all()
        assert [e.event_type for e in events] == [AuditEventType.POLICY_REJECTED]
        assert events[0].detail["reason"]

        request = ApprovalRequestRepository.get_by_step(
            db, tenant_id=stub.calls[0]["tenant_id"], step_run_id=stub.calls[0]["step_id"],
        )
        assert request is not None
        assert request.status == ApprovalRequestStatus.REJECTED
        assert ApprovalRequestRepository.get_pending(db, tenant_id=stub.calls[0]["tenant_id"]) == []

    def test_completed_returns_200_and_audits(self, app_and_client, admin_token):
        from apps.api_server.dependencies import get_execution_orchestrator
        from apps.api_server.main import app

        client, db = app_and_client
        stub = _StubOrchestrator(lambda kw: StepExecutionResult(
            step_id=kw["step_id"], tool_name=kw["tool_name"],
            status="completed", output={"windows": ["stub"]},
        ))
        app.dependency_overrides[get_execution_orchestrator] = lambda: stub

        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["data"] == {"windows": ["stub"]}

        events = db.query(AuditEvent).filter(AuditEvent.step_id == stub.calls[0]["step_id"]).all()
        assert [e.event_type for e in events] == [AuditEventType.STEP_COMPLETED]
        assert events[0].task_id is None

    def test_failed_returns_500_and_audits(self, app_and_client, admin_token):
        from apps.api_server.dependencies import get_execution_orchestrator
        from apps.api_server.main import app

        client, db = app_and_client
        stub = _StubOrchestrator(lambda kw: StepExecutionResult(
            step_id=kw["step_id"], tool_name=kw["tool_name"],
            status="failed", error="provider down",
        ))
        app.dependency_overrides[get_execution_orchestrator] = lambda: stub

        resp = client.get(
            "/api/v1/desktop/screenshot",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Screenshot failed"

        events = db.query(AuditEvent).filter(AuditEvent.step_id == stub.calls[0]["step_id"]).all()
        assert [e.event_type for e in events] == [AuditEventType.STEP_FAILED]
        assert events[0].detail["error"] == "provider down"

    def test_caller_identity_reaches_the_chain_and_the_audit(self, app_and_client, admin_token):
        from apps.api_server.dependencies import get_execution_orchestrator, get_user_edition
        from apps.api_server.main import app
        from packages.db.repositories.auth_repo import AuthRepository

        client, db = app_and_client
        stub = _StubOrchestrator(lambda kw: StepExecutionResult(
            step_id=kw["step_id"], tool_name=kw["tool_name"], status="completed", output={},
        ))
        app.dependency_overrides[get_execution_orchestrator] = lambda: stub

        resp = client.post(
            "/api/v1/desktop/windows",
            json={"action": "list"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 200

        # Same derivation as get_current_actor_scope / get_user_edition.
        user = AuthRepository.get_by_username(db, "admin")
        kw = stub.calls[0]
        assert kw["tenant_id"] == (getattr(user, "tenant_id", None) or "default")
        assert kw["requester_principal_id"] == str(user.id)
        assert kw["edition"] == get_user_edition(user=user, db=db, x_edition=None)

        events = db.query(AuditEvent).filter(AuditEvent.step_id == kw["step_id"]).all()
        assert [e.actor for e in events] == [str(user.id)]

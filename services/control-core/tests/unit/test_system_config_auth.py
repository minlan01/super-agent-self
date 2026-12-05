"""Route-level auth gates of the ``system_config`` and ``kernel_events`` routers.

``system_config`` carries ``require_system_access`` router-wide (GET → system:read,
other methods → system:write; ``/estop`` only needs a login), the sandbox,
autostart, restore, shell and the 15 packaged-UI-unused system operations add
``require_admin`` on top.
``kernel_events`` carries ``require_permission("chat", "read")`` router-wide and
``require_admin`` on its three POSTs.

These tests pin the gate, not the handlers: "allowed" means the status code is
neither 401 nor 403.

Fixtures follow tests/security/test_rbac_security.py (REQUIRE_AUTH=1, an
in-memory DB with the seeded roles, real Bearer tokens) on a bare app the way
tests/unit/test_api_slots_generate.py mounts it: main.py only includes
system_config under the desktop route registry, which is picked at import time.
"""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api_server.dependencies import get_db
from apps.api_server.routes import kernel_events, system_config
from packages.auth.auth_service import create_access_token
from packages.auth.rbac import get_rbac_service
from packages.config import clear_settings_cache
from packages.db.repositories.auth_repo import AuthRepository
from packages.db.repositories.rbac_repo import RBACRepository

SYSTEM = "/api/v1/system"
KERNEL = "/api/v1/kernel"
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

# The four writers that add require_admin on top of the router gate.
ADMIN_WRITERS = [
    pytest.param("post", "/sandbox", {"paths": []}, id="sandbox"),
    pytest.param("post", "/daemon", {"action": "install"}, id="daemon"),
    pytest.param("post", "/backup/restore", {"file": "stub.db"}, id="backup-restore"),
    pytest.param("post", "/terminal", {"command": "echo hi"}, id="terminal"),
]
# What the stubbed callees of each writer record once its handler has run.
WRITER_CALLS = {
    "/sandbox": ["sandbox.save"],
    "/daemon": ["daemon.install"],
    "/backup/restore": ["backup.create", "backup.restore"],
    "/terminal": ["terminal.run"],
}


# ── Fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def side_effects(monkeypatch):
    """Replace every callee with a real-world effect by a recording no-op.

    The shell, restore, autostart and sandbox-whitelist writers, the e-stop
    sentinel and whatever the routes with a path parameter call (deleting a
    schedule job, an API slot, a template or a backup; reading or reviewing a
    rollout) must never run for real in this module, whatever the request under
    test does — even when the gate under test is missing and the handler runs.
    The handlers import these names lazily, so patching the module attribute is
    what they pick up. Yields the list of what was called.
    """
    calls: list[str] = []

    async def run_terminal_command(command, timeout=30):
        calls.append("terminal.run")
        return {"stdout": "", "stderr": "", "returncode": 0}

    def install_daemon(command=None):
        calls.append("daemon.install")
        return {"installed": True}

    def remove_daemon():
        calls.append("daemon.remove")
        return {"installed": False}

    def create_backup(db_url, backup_dir):
        calls.append("backup.create")
        return "stub.db"

    def restore_backup(db_url, backup_path, backup_dir=None):
        calls.append("backup.restore")
        return True

    def save(self, raw_paths):
        calls.append("sandbox.save")
        return {"whitelist": []}

    def set_estop(on, reason=""):
        calls.append("estop.on" if on else "estop.off")
        return {"active": on}

    def delete_job(self, job_id):
        calls.append("schedule.delete")
        return True

    def delete_slot(name):
        calls.append("api-slot.delete")
        return True

    def delete_template(name):
        calls.append("template.delete")
        return True

    def delete_backup(backup_path, backup_dir):
        calls.append("backup.delete")
        return True

    def read_rollout(task_id):
        calls.append("rollout.read")
        return []

    async def review_rollout(task_id):
        calls.append("review.run")
        return None

    monkeypatch.setattr(
        "packages.kernel.terminal_bus_dag.run_terminal_command", run_terminal_command
    )
    monkeypatch.setattr("packages.platform.windows.daemon.install_daemon", install_daemon)
    monkeypatch.setattr("packages.platform.windows.daemon.remove_daemon", remove_daemon)
    monkeypatch.setattr("packages.admin.backup_service.BackupService.create_backup", create_backup)
    monkeypatch.setattr(
        "packages.admin.backup_service.BackupService.restore_backup", restore_backup
    )
    monkeypatch.setattr("packages.security.sandbox_whitelist.SandboxWhitelist.save", save)
    monkeypatch.setattr("packages.kernel.watchdog_tools.set_estop", set_estop)
    monkeypatch.setattr("packages.cron.jobs.JobStore.delete_job", delete_job)
    monkeypatch.setattr("packages.executor.tools.capability_tools.delete_slot", delete_slot)
    monkeypatch.setattr("packages.kernel.task_templates.delete_template", delete_template)
    monkeypatch.setattr("packages.admin.backup_service.BackupService.delete_backup", delete_backup)
    monkeypatch.setattr("packages.kernel.rollout.read", read_rollout)
    monkeypatch.setattr("packages.kernel.review_engine.review_rollout", review_rollout)
    return calls


@pytest.fixture
def secure_app(db, monkeypatch, tmp_path):
    """Both routers on a bare app, auth on, the seeded roles in the shared ``db``."""
    monkeypatch.setenv("REQUIRE_AUTH", "1")
    clear_settings_cache()
    # Handlers that read or create files under the data dir stay inside tmp_path.
    monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
    # POST /backup/restore only reaches its callees when the named backup exists.
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "stub.db").write_bytes(b"not a real backup")
    RBACRepository.seed_default_roles_and_permissions(db)
    db.commit()

    app = FastAPI()
    app.include_router(system_config.router, prefix=SYSTEM)
    app.include_router(kernel_events.router, prefix=KERNEL)

    def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    yield TestClient(app), db
    app.dependency_overrides.clear()
    # No Settings built for this fixture outlives it.
    clear_settings_cache()


def _make_user(db, username, role_name):
    """Create a user, bind the seeded RBAC role, return (user, Bearer token).

    Same helper as tests/security/test_rbac_security.py, plus the cache
    invalidation tests/integration/conftest.py::make_auth_header does.
    """
    user = AuthRepository.create_user(db, username=username, password="pass123")
    db.commit()
    role = RBACRepository.get_role_by_name(db, role_name)
    assert role is not None, f"role {role_name!r} is not seeded"
    RBACRepository.assign_role_to_user(db, user_id=user.id, role_id=role.id)
    db.commit()
    get_rbac_service().invalidate_user_cache(user.id)
    token = create_access_token({"sub": user.id, "username": user.username})
    return user, token


def _client_as(secure_app, role_name, username):
    client, db = secure_app
    _, token = _make_user(db, username, role_name)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def anonymous(secure_app):
    return secure_app[0]


@pytest.fixture
def viewer(secure_app):
    # system:read only.
    return _client_as(secure_app, "viewer", "auth-viewer")


@pytest.fixture
def operator(secure_app):
    # Everything but *:admin and system:write.
    return _client_as(secure_app, "operator", "auth-operator")


@pytest.fixture
def admin(secure_app):
    return _client_as(secure_app, "admin", "auth-admin")


@pytest.fixture
def plain_user(secure_app):
    # The default role: chat:read / chat:write, no system:* permission.
    return _client_as(secure_app, "user", "auth-user")


@pytest.fixture
def system_writer(secure_app):
    """A custom role holding ``system:write`` and nothing else, one user on it."""
    client, db = secure_app
    write_perm = RBACRepository.get_permission_by_resource_action(db, "system", "write")
    assert write_perm is not None, "system:write is not seeded"
    role = RBACRepository.create_role(db, name="system-writer", description="system:write only")
    RBACRepository.assign_permission_to_role(db, role.id, write_perm.id)
    db.commit()
    user, token = _make_user(db, "auth-system-writer", "system-writer")
    assert set(RBACRepository.get_user_permission_strings(db, user.id)) == {"system:write"}
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def _mounted_operations():
    """(METHOD, concrete path) of every operation the two routers mount."""
    app = FastAPI()
    app.include_router(system_config.router, prefix=SYSTEM)
    app.include_router(kernel_events.router, prefix=KERNEL)
    return [
        (method.upper(), re.sub(r"\{[^}]+\}", "x", path))
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method.upper() in HTTP_METHODS
    ]


MOUNTED_OPERATIONS = _mounted_operations()


# ── A. Every route of both routers is gated ───────────────────────────────


class TestRouterGateCoversEveryRoute:
    """An anonymous call on any route of either router is a 401.

    A new endpoint added to one of the routers without a gate turns its case red.
    """

    @pytest.mark.parametrize("operation", MOUNTED_OPERATIONS, ids=" ".join)
    def test_anonymous_call_is_401(self, anonymous, operation):
        method, path = operation
        resp = anonymous.request(method, path)
        assert resp.status_code == 401, f"{method} {path} -> {resp.status_code}"

    def test_enumeration_covers_every_route_of_both_routers(self):
        assert all(path.startswith((SYSTEM, KERNEL)) for _, path in MOUNTED_OPERATIONS)
        assert len(MOUNTED_OPERATIONS) == (
            len(system_config.router.routes) + len(kernel_events.router.routes)
        )


# ── B. viewer ────────────────────────────────────────────────────────────


class TestViewer:
    def test_get_is_allowed(self, viewer):
        assert viewer.get(f"{SYSTEM}/api-slots").status_code not in (401, 403)

    def test_write_is_403(self, viewer, side_effects):
        resp = viewer.post(f"{SYSTEM}/api-slots", json={"name": "x", "base_url": "https://8.8.8.8"})
        assert resp.status_code == 403
        assert side_effects == []

    @pytest.mark.parametrize(("method", "path", "body"), ADMIN_WRITERS)
    def test_admin_writer_is_403(self, viewer, side_effects, method, path, body):
        resp = viewer.request(method.upper(), SYSTEM + path, json=body)
        assert resp.status_code == 403
        assert side_effects == []


# ── C. operator ──────────────────────────────────────────────────────────


class TestOperator:
    def test_get_is_allowed(self, operator):
        assert operator.get(f"{SYSTEM}/api-slots").status_code not in (401, 403)

    def test_write_is_403(self, operator, side_effects):
        resp = operator.post(f"{SYSTEM}/api-slots", json={"name": "x", "base_url": "https://8.8.8.8"})
        assert resp.status_code == 403
        assert side_effects == []


# ── D. system:write without system:admin ─────────────────────────────────


class TestSystemWriterWithoutAdmin:
    """No seeded role has ``system:write`` without ``system:admin``: viewer,
    operator and user are stopped by the router gate already. Only the custom
    ``system:write`` role proves the four writers are closed by the admin gate."""

    @pytest.mark.parametrize(("method", "path", "body"), ADMIN_WRITERS)
    def test_admin_writer_is_403(self, system_writer, side_effects, method, path, body):
        resp = system_writer.request(method.upper(), SYSTEM + path, json=body)
        assert resp.status_code == 403
        assert side_effects == []

    def test_plain_write_is_allowed(self, system_writer):
        # Control for the four 403s above: a write that needs system:write only
        # goes through the router gate, so they come from the admin gate.
        resp = system_writer.post(
            f"{SYSTEM}/api-slots", json={"name": "x", "base_url": "https://8.8.8.8"}
        )
        assert resp.status_code not in (401, 403), resp.text
        # The handler ran to the end: it answered with the saved slot.
        assert resp.json()["data"]["name"] == "x"


# ── E. admin ─────────────────────────────────────────────────────────────


class TestAdmin:
    def test_get_is_allowed(self, admin):
        assert admin.get(f"{SYSTEM}/api-slots").status_code not in (401, 403)

    @pytest.mark.parametrize(("method", "path", "body"), ADMIN_WRITERS)
    def test_admin_writer_is_allowed(self, admin, side_effects, method, path, body):
        resp = admin.request(method.upper(), SYSTEM + path, json=body)
        assert resp.status_code not in (401, 403)
        # The handler ran — on the no-op, never on the real callee.
        assert side_effects == WRITER_CALLS[path]


# ── F. REQUIRE_AUTH=false ────────────────────────────────────────────────


class TestAuthDisabled:
    def test_anonymous_get_is_allowed(self, anonymous, monkeypatch):
        monkeypatch.setenv("REQUIRE_AUTH", "0")
        clear_settings_cache()
        assert anonymous.get(f"{SYSTEM}/api-slots").status_code not in (401, 403)
        assert anonymous.get(f"{KERNEL}/stats").status_code not in (401, 403)

    def test_anonymous_kernel_post_is_allowed(self, anonymous, side_effects, monkeypatch):
        # The dev-mode pass-through of require_permission covers require_admin
        # too: the anonymous POST reaches the handler (400: no such turn).
        monkeypatch.setenv("REQUIRE_AUTH", "0")
        clear_settings_cache()
        resp = anonymous.post(f"{KERNEL}/turns/x/cancel")
        assert resp.status_code not in (401, 403), f"turns/x/cancel -> {resp.status_code}"
        assert side_effects == []


# ── G. kernel_events ─────────────────────────────────────────────────────


# The POSTs of the router, admin-gated like the unused system ops (no caller).
KERNEL_POSTS = ["cancel", "resume", "fork"]


class TestKernelEvents:
    def test_default_user_can_read(self, plain_user):
        assert plain_user.get(f"{KERNEL}/stats").status_code not in (401, 403)

    # viewer is the seeded role with chat:read and no chat:write or admin. The
    # `user` role seeds chat:write as well, so it is not a "reader without write".
    @pytest.mark.parametrize("action", KERNEL_POSTS)
    def test_reader_without_chat_write_cannot_post(self, viewer, action):
        assert viewer.get(f"{KERNEL}/stats").status_code not in (401, 403)
        assert viewer.post(f"{KERNEL}/turns/x/{action}").status_code == 403

    def test_anonymous_get_is_401(self, anonymous):
        assert anonymous.get(f"{KERNEL}/stats").status_code == 401


# ── H. /estop needs a login only ─────────────────────────────────────────


class TestEstop:
    def test_any_logged_in_account_can_trigger_it(self, plain_user, side_effects):
        resp = plain_user.post(f"{SYSTEM}/estop", json={"action": "on", "reason": "test"})
        assert resp.status_code not in (401, 403)
        assert side_effects == ["estop.on"]

    def test_anonymous_is_401(self, anonymous, side_effects):
        resp = anonymous.post(f"{SYSTEM}/estop", json={"action": "on"})
        assert resp.status_code == 401
        assert side_effects == []

    def test_disabled_account_is_403(self, secure_app, side_effects):
        client, db = secure_app
        user, token = _make_user(db, "auth-disabled", "user")
        user.is_active = False
        db.commit()
        resp = client.post(
            f"{SYSTEM}/estop", json={"action": "on"}, headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 403
        assert side_effects == []


# ── I. A path parameter that reads as "estop" is not /estop ───────────────

# The system_config routes with a path parameter. The gate keys the /estop
# exception on the route template, so "/backup/estop" — the concrete path of
# "/backup/{name}" — takes the regular permission check like every other call.
ESTOP_LOOKALIKES = [
    pytest.param("GET", "/rollouts/{task_id}", id="rollouts"),
    pytest.param("GET", "/review/{task_id}", id="review"),
    pytest.param("DELETE", "/schedule/{job_id}", id="schedule"),
    pytest.param("DELETE", "/api-slots/{name}", id="api-slots"),
    pytest.param("DELETE", "/templates/{name}", id="templates"),
    pytest.param("DELETE", "/backup/{name}", id="backup"),
]


class TestEstopLookalike:
    @pytest.mark.parametrize(("method", "path"), ESTOP_LOOKALIKES)
    def test_without_system_permission_is_403(self, plain_user, side_effects, method, path):
        resp = plain_user.request(method, SYSTEM + re.sub(r"\{[^}]+\}", "estop", path))
        assert resp.status_code == 403, f"{method} {path} -> {resp.status_code}"
        # The handler did not run — nothing was read or deleted, not even as a no-op.
        assert side_effects == []

    def test_the_real_estop_stays_open_to_the_same_account(self, plain_user, side_effects):
        assert plain_user.get(f"{SYSTEM}/estop").status_code not in (401, 403)
        resp = plain_user.post(f"{SYSTEM}/estop", json={"action": "on"})
        assert resp.status_code not in (401, 403)
        assert side_effects == ["estop.on"]


# ── J. The unused system ops and the kernel turn writes are admin-gated ──

# The 15 system operations the packaged UI never calls, admin-only on top of the
# router gate, and the three kernel turn writes swapped from chat:write to
# require_admin (no production caller, no ownership data to key a check on).
# The 4th element names the non-admin client that already passes the router
# gate — GET on system:read (operator), anything else on system:write
# (system_writer) — so the pinned 403 can only come from require_admin.
UNUSED_SYSTEM_OPS = [
    pytest.param("get", "/daemon", None, "operator", id="get-daemon"),
    pytest.param("get", "/plugins", None, "operator", id="get-plugins"),
    pytest.param("post", "/plugins", {"name": "x"}, "system_writer", id="post-plugins"),
    pytest.param("post", "/moa", {"prompt": "hello world"}, "system_writer", id="post-moa"),
    pytest.param(
        "post", "/write-protect", {"path": "x"}, "system_writer", id="post-write-protect"
    ),
    pytest.param("get", "/skill-lifecycle", None, "operator", id="get-skill-lifecycle"),
    pytest.param(
        "post",
        "/skill-lifecycle",
        {"candidate_id": "abc", "action": "approve"},
        "system_writer",
        id="post-skill-lifecycle",
    ),
    pytest.param("get", "/cost", None, "operator", id="get-cost"),
    pytest.param("get", "/usage", None, "operator", id="get-usage"),
    pytest.param("get", "/backup", None, "operator", id="get-backup"),
    pytest.param("post", "/backup", None, "system_writer", id="post-backup"),
    pytest.param("delete", "/backup/x", None, "system_writer", id="delete-backup"),
    pytest.param("get", "/consensus", None, "operator", id="get-consensus"),
    pytest.param("post", "/consensus", {"action": "list"}, "system_writer", id="post-consensus"),
    pytest.param("post", "/dag", {"action": "graph"}, "system_writer", id="post-dag"),
]


class TestAdminGateOnUnusedEndpoints:
    """Non-admin fixtures never reach the handlers. A 403 on the 15 system
    operations can only come from require_admin: the GETs pass the router gate
    on system:read (operator), the writes on system:write (system_writer), and
    neither client holds system:admin. chat:write without admin is 403 on the
    kernel turn writes. Only rejection is pinned — an allowed call would really
    execute these handlers."""

    @pytest.mark.parametrize(("method", "path", "body", "client_name"), UNUSED_SYSTEM_OPS)
    def test_non_admin_is_403(self, side_effects, request, method, path, body, client_name):
        client = request.getfixturevalue(client_name)
        resp = client.request(method.upper(), SYSTEM + path, json=body)
        assert resp.status_code == 403, f"{method} {path} -> {resp.status_code}"
        assert side_effects == []

    @pytest.mark.parametrize("action", KERNEL_POSTS)
    def test_chat_writer_without_admin_is_403(self, plain_user, side_effects, action):
        resp = plain_user.post(f"{KERNEL}/turns/x/{action}")
        assert resp.status_code == 403, f"turns/x/{action} -> {resp.status_code}"
        assert side_effects == []


# ── K. The admin passes the new gates ────────────────────────────────────


class TestAdminPassesNewGates:
    """The forward cases for the gates above: an admin request gets through
    require_admin and reaches the handler. There is no turn "x" in any
    session, so the kernel handlers answer with their own deterministic
    errors (kernel_events.py: cancel/resume 400, fork 404) — the exact code
    pins that the handler ran, not the gate."""

    @pytest.mark.parametrize(
        ("action", "status"), [("cancel", 400), ("resume", 400), ("fork", 404)]
    )
    def test_admin_reaches_the_turn_handlers(self, admin, side_effects, action, status):
        resp = admin.post(f"{KERNEL}/turns/x/{action}")
        assert resp.status_code == status, f"turns/x/{action} -> {resp.status_code}"
        # The handler ran to its not-found error, touching none of the callees.
        assert side_effects == []

    def test_admin_reads_a_gated_system_endpoint(self, admin):
        # GET /cost is a read-only cost-tracker summary: no callee of the
        # side_effects fixture, no external request, no file write.
        assert admin.get(f"{SYSTEM}/cost").status_code not in (401, 403)

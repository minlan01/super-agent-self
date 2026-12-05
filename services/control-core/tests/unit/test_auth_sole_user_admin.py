"""The "only enabled account gets admin" rule of routes/auth.py, evaluated
when an account registers and again when it logs in (local or SSO).

``_ensure_rbac_role`` gives the admin role to a registering or logging-in user
that has no admin role when it is the only enabled account; with several
enabled accounts nothing is elevated. Driven through the real register, login
and SSO-callback routes on a bare app, the way
tests/integration/test_rbac_integration.py drives login: REQUIRE_AUTH=1, the
shared in-memory ``db`` with the seeded roles, ``get_db`` overridden.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api_server.dependencies import get_db
from apps.api_server.routes.auth import router as auth_router
from packages.auth.rbac import get_rbac_service
from packages.auth.sso import SSOConfig, SSOService
from packages.config import clear_settings_cache
from packages.db.models import AuditEvent, AuditEventType, User
from packages.db.repositories.auth_repo import AuthRepository
from packages.db.repositories.rbac_repo import RBACRepository

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
SSO_CALLBACK = "/api/v1/auth/sso/callback"
PASSWORD = "sole-owner-pass-123"


@pytest.fixture
def auth_client(db, monkeypatch):
    monkeypatch.setenv("REQUIRE_AUTH", "1")
    clear_settings_cache()
    # What startup does on a fresh install; the users table starts empty.
    RBACRepository.seed_default_roles_and_permissions(db)
    db.commit()

    app = FastAPI()
    app.include_router(auth_router, prefix="/api/v1/auth")

    def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    yield TestClient(app), db
    app.dependency_overrides.clear()
    # No Settings built for this fixture outlives it.
    clear_settings_cache()


def _register(client, username):
    resp = client.post(REGISTER, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 201, resp.text


def _login(client, username):
    resp = client.post(LOGIN, json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["token"]


def _role_names(db, username):
    """Names of the RBAC roles bound to the user (not the legacy User.role)."""
    user = AuthRepository.get_by_username(db, username)
    return {role.name for role in RBACRepository.get_user_roles(db, user.id)}


def _sso_login(client, monkeypatch, sso_id, method="get"):
    """Log an existing user in through the real SSO callback route with a
    stubbed IdP: the service is a real SSOService (enabled, JIT provisioning
    on) so ``find_or_create_user`` runs its real matching — only
    ``handle_callback``, which would talk to the IdP, returns fixed data.
    """
    config = SSOConfig()
    config._loaded = True
    config.enabled = True
    config.client_id = "test-client"
    config.provider = "google"
    config.auto_create_users = True
    config.default_role_on_create = "user"
    service = SSOService(config)

    async def _handle_callback(code, state):
        return {
            "user_info": {"sub": sso_id, "email": f"{sso_id}@idp.example.com"},
            "state_data": {},
        }

    service.handle_callback = _handle_callback

    async def _fake_get_sso_service():
        return service

    monkeypatch.setattr("apps.api_server.routes.auth.get_sso_service", _fake_get_sso_service)
    if method == "post":
        return client.post(SSO_CALLBACK, json={"code": "stub-code", "state": "stub-state"})
    return client.get(f"{SSO_CALLBACK}?code=stub-code&state=stub-state", follow_redirects=False)


class TestSoleEnabledUserGetsAdmin:
    def test_first_registered_user_is_admin_after_login(self, auth_client):
        client, db = auth_client
        _register(client, "owner")
        _login(client, "owner")
        assert _role_names(db, "owner") == {"user", "admin"}

    def test_second_user_stays_plain_and_the_first_keeps_its_roles(self, auth_client):
        client, db = auth_client
        _register(client, "owner")
        _login(client, "owner")
        roles_before = _role_names(db, "owner")
        assert roles_before == {"user", "admin"}

        _register(client, "helper")
        _login(client, "helper")

        assert _role_names(db, "helper") == {"user"}
        assert _role_names(db, "owner") == roles_before

    def test_second_user_is_promoted_once_the_first_is_disabled(self, auth_client):
        client, db = auth_client
        _register(client, "owner")
        _login(client, "owner")
        _register(client, "helper")
        assert _role_names(db, "helper") == {"user"}

        # The permission cache now holds the helper's pre-admin answer.
        rbac = get_rbac_service()
        helper_id = AuthRepository.get_by_username(db, "helper").id
        assert rbac.check_permission(db, helper_id, "system", "read") is False

        owner = AuthRepository.get_by_username(db, "owner")
        owner.is_active = False
        db.commit()
        _login(client, "helper")

        assert _role_names(db, "helper") == {"user", "admin"}
        # The login dropped the cached pre-admin permissions as well.
        assert rbac.check_permission(db, helper_id, "system", "admin") is True

    def test_two_enabled_users_are_never_elevated(self, auth_client):
        client, db = auth_client
        # Two accounts from before the rule existed: no RBAC row yet.
        for username in ("legacy_a", "legacy_b"):
            AuthRepository.create_user(db, username=username, password=PASSWORD)
        db.commit()

        for username in ("legacy_a", "legacy_b", "legacy_a"):
            _login(client, username)

        assert _role_names(db, "legacy_a") == {"user"}
        assert _role_names(db, "legacy_b") == {"user"}


# ── The elevation leaves a trace ──────────────────────────────────────────


def _elevation_events(db):
    """The ROLE_ASSIGNED audit events written by the sole-user rule.

    A manual assignment (routes/rbac.py) writes the same event type; the
    ``reason`` key tells the automatic one apart.
    """
    return [
        event
        for event in db.scalars(
            select(AuditEvent).where(AuditEvent.event_type == AuditEventType.ROLE_ASSIGNED)
        )
        if (event.detail or {}).get("reason") == "sole_enabled_user"
    ]


class TestSoleUserElevationIsAudited:
    def test_elevation_writes_one_role_assigned_event(self, auth_client):
        client, db = auth_client
        _register(client, "owner")
        _login(client, "owner")
        owner = AuthRepository.get_by_username(db, "owner")
        admin_role = RBACRepository.get_role_by_name(db, "admin")

        events = _elevation_events(db)
        assert len(events) == 1
        assert events[0].actor == owner.id
        assert events[0].detail == {
            "user_id": owner.id,
            "role_ids": [admin_role.id],
            "reason": "sole_enabled_user",
        }

        # A second login of the now-admin owner elevates nothing: no second event.
        _login(client, "owner")
        assert len(_elevation_events(db)) == 1

    def test_no_elevation_no_event(self, auth_client):
        client, db = auth_client
        for username in ("legacy_a", "legacy_b"):
            AuthRepository.create_user(db, username=username, password=PASSWORD)
        db.commit()
        for username in ("legacy_a", "legacy_b", "legacy_a"):
            _login(client, username)

        assert _elevation_events(db) == []


class TestSoleUserRuleOnSSOLogin:
    """The rule also holds on the SSO login path for a pre-existing account:
    the sole enabled user is elevated (and audited), with several enabled
    users nobody is."""

    def test_sole_existing_user_is_elevated_and_audited(self, auth_client, monkeypatch):
        client, db = auth_client
        user = AuthRepository.create_user(db, username="sso_owner", password=PASSWORD)
        user.sso_id = "sso-owner-1"
        db.commit()

        resp = _sso_login(client, monkeypatch, "sso-owner-1")

        # RedirectResponse's default: 307 Temporary Redirect.
        assert resp.status_code == 307, resp.text
        assert _role_names(db, "sso_owner") == {"user", "admin"}
        admin_role = RBACRepository.get_role_by_name(db, "admin")
        events = [event for event in _elevation_events(db) if event.actor == user.id]
        assert len(events) == 1
        assert events[0].detail == {
            "user_id": user.id,
            "role_ids": [admin_role.id],
            "reason": "sole_enabled_user",
        }

    def test_two_enabled_users_sso_login_does_not_elevate(self, auth_client, monkeypatch):
        client, db = auth_client
        sso_a = AuthRepository.create_user(db, username="sso_a", password=PASSWORD)
        sso_a.sso_id = "sso-a-1"
        AuthRepository.create_user(db, username="sso_b", password=PASSWORD)
        db.commit()

        resp = _sso_login(client, monkeypatch, "sso-a-1")

        assert resp.status_code == 307, resp.text
        # sso_a logged in and keeps exactly the default role; sso_b never
        # logged in, so only the elevation events can say nobody was promoted.
        assert _role_names(db, "sso_a") == {"user"}
        assert _elevation_events(db) == []

    def test_disabled_existing_user_sso_login_gets_403(self, auth_client, monkeypatch):
        client, db = auth_client
        user = AuthRepository.create_user(db, username="sso_disabled", password=PASSWORD)
        user.sso_id = "sso-disabled-1"
        user.is_active = False
        db.commit()
        users_before = len(db.scalars(select(User)).all())

        resp = _sso_login(client, monkeypatch, "sso-disabled-1")

        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "Account is disabled"
        assert "token" not in resp.json()
        assert _elevation_events(db) == []
        # the rejection happens before any audit trail or provisioning: no
        # SSO_LOGIN / SSO_USER_CREATED / ROLE_ASSIGNED rows, no new user
        rejected_types = {
            AuditEventType.SSO_LOGIN,
            AuditEventType.SSO_USER_CREATED,
            AuditEventType.ROLE_ASSIGNED,
        }
        assert db.scalars(
            select(AuditEvent).where(AuditEvent.event_type.in_(rejected_types))
        ).all() == []
        assert len(db.scalars(select(User)).all()) == users_before

    def test_disabled_user_post_callback_gets_403(self, auth_client, monkeypatch):
        """Same disabled account over POST /sso/callback: the 403 must survive
        the route's except-chain instead of being swallowed into a 500."""
        client, db = auth_client
        user = AuthRepository.create_user(
            db, username="sso_disabled_post", password=PASSWORD
        )
        user.sso_id = "sso-disabled-post-1"
        user.is_active = False
        db.commit()

        resp = _sso_login(client, monkeypatch, "sso-disabled-post-1", method="post")

        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "Account is disabled"
        assert "token" not in resp.json()

    def test_new_sso_user_still_logs_in(self, auth_client, monkeypatch):
        client, db = auth_client
        # A bystander enabled account keeps the newcomer below the sole-user
        # rule, so the assertion stays on the plain provisioning path.
        AuthRepository.create_user(db, username="sso_bystander", password=PASSWORD)
        db.commit()

        resp = _sso_login(client, monkeypatch, "sso-new-1")

        assert resp.status_code == 307, resp.text
        assert _role_names(db, "sso-new-1") == {"user"}
        assert _elevation_events(db) == []


class TestSSOCallbackNotConfigured:
    """SSO switched off: the callback must answer 400 ("SSO is not
    configured") on both GET and POST — not fall through to the catch-all
    500."""

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_sso_not_enabled_callback_gets_400(self, auth_client, monkeypatch, method):
        client, _ = auth_client
        config = SSOConfig()
        config._loaded = True
        config.enabled = False
        service = SSOService(config)

        async def _fake_get_sso_service():
            return service

        monkeypatch.setattr(
            "apps.api_server.routes.auth.get_sso_service", _fake_get_sso_service
        )

        if method == "post":
            resp = client.post(
                SSO_CALLBACK, json={"code": "stub-code", "state": "stub-state"}
            )
        else:
            resp = client.get(
                f"{SSO_CALLBACK}?code=stub-code&state=stub-state", follow_redirects=False
            )

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "SSO is not configured"

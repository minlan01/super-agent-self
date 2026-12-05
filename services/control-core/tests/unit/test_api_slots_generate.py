"""POST /api/v1/system/api-slots/generate — LLM output never opts a slot out
of the SSRF gate and never supplies its key."""

from __future__ import annotations

import json
import logging
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import apps.api_server.dependencies as dependencies
from apps.api_server.routes import system_config
from packages.executor.tools.capability_tools import save_slot
from packages.security import secret_store

# IP literals only: the SSRF guard resolves hostnames for real, so the tests
# must not depend on DNS or on the outside world.
PUBLIC_BASE_URL = "https://8.8.8.8"
PRIVATE_BASE_URL = "http://127.0.0.1:9/"
DOC = "POST /v1/chat   Authorization: Bearer <key>   " + "x" * 40  # min_length=20
GENERATE = "/api/v1/system/api-slots/generate"
CREATE = "/api/v1/system/api-slots"
# The slot store file, as written by save_slot: <ZCODE_DATA_DIR>/api_slots.json
SLOTS_FILE = "api_slots.json"


class _FakeRouter:
    """Stands in for ProviderRouter: replies with a canned LLM message."""

    def __init__(self, content: str):
        self._content = content

    async def generate_json(self, messages, **kwargs):
        return types.SimpleNamespace(content=self._content)


@pytest.fixture
def fake_keyring(monkeypatch):
    """In-memory keyring — nothing is read from or written to the real one."""
    store: dict[tuple[str, str], str] = {}
    fake = types.SimpleNamespace(
        get_keyring=lambda: fake,
        set_password=lambda service, name, value: store.__setitem__((service, name), value),
        get_password=lambda service, name: store.get((service, name)),
        delete_password=lambda service, name: store.pop((service, name), None),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return store


@pytest.fixture
def slots_dir(tmp_path, monkeypatch):
    # Same isolation as tests/web/verify_batch*.py: ZCODE_DATA_DIR points at a
    # temp dir, so api_slots.json and the secret fallback file never touch the
    # real data directory.
    monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
    return tmp_path


def _slots_file(slots_dir):
    return slots_dir / SLOTS_FILE


def _slots_on_disk(slots_dir) -> list[dict]:
    # Read back independently of production code (no _slots_path()).
    path = _slots_file(slots_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


@pytest.fixture
def llm(monkeypatch):
    """get_provider_router() → a router that replies with a canned LLM message."""

    def reply(proposal) -> None:
        text = proposal if isinstance(proposal, str) else json.dumps(proposal)
        monkeypatch.setattr(dependencies, "get_provider_router", lambda: _FakeRouter(text))

    return reply


@pytest.fixture
def client(monkeypatch):
    # The real router on a bare app (same pattern as the other route tests):
    # main.py only mounts system_config under the desktop route registry,
    # which is picked at import time, so going through the full app would make
    # these tests depend on the import order of the session.
    app = FastAPI()
    app.include_router(system_config.router, prefix="/api/v1/system")

    # The router carries the require_system_access gate (system:write for these
    # POSTs). Same pairing as tests/unit/test_backup_restore.py: a synthetic
    # admin, no DB and require_auth off — these tests are about the slot
    # logic, not about RBAC.
    from apps.api_server.dependencies import _resolve_current_user
    from apps.api_server.dependencies import get_db as _get_db_dep
    from packages.config import SecuritySettings, Settings
    from packages.db.models import User, UserRole

    def _mock_get_db():
        yield None

    app.dependency_overrides[_get_db_dep] = _mock_get_db

    fake_user = User(
        id="test-admin",
        username="admin",
        email=None,
        hashed_password="",
        role=UserRole.ADMIN,
        is_active=True,
    )

    def _mock_current_user():
        return fake_user

    app.dependency_overrides[_resolve_current_user] = _mock_current_user
    fake_settings = Settings(security=SecuritySettings(require_auth=False))
    monkeypatch.setattr(dependencies, "get_settings", lambda: fake_settings)
    return TestClient(app)


def _generate(client, *, save: bool = True):
    return client.post(GENERATE, json={"doc": DOC, "save": save})


# ── allow_local from the model is never honoured ────────────────────────────


class TestGenerateNeverTrustsAllowLocal:
    def test_private_base_url_with_allow_local_is_rejected(
        self, client, llm, slots_dir, fake_keyring
    ):
        llm({"name": "x", "base_url": PRIVATE_BASE_URL, "allow_local": True})

        resp = _generate(client)

        assert resp.status_code == 400
        assert "allow_local" in resp.json()["detail"]
        assert _slots_on_disk(slots_dir) == []

    def test_public_base_url_ignores_smuggled_allow_local_and_api_key(
        self, client, llm, slots_dir, fake_keyring
    ):
        llm({
            "name": "x", "base_url": PUBLIC_BASE_URL, "description": "d",
            "allow_local": True, "api_key": "zzz",
        })

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["proposal"] == {
            "name": "x", "base_url": PUBLIC_BASE_URL,
            "auth_header": None, "auth_scheme": None, "description": "d",
        }
        assert data["saved"]["allow_local"] is False
        assert data["saved"]["api_key"] == ""
        assert [(s["name"], s["allow_local"]) for s in _slots_on_disk(slots_dir)] == [("x", False)]
        assert secret_store.get_secret("apislot:x") is None
        assert fake_keyring == {}

    def test_warning_names_the_dropped_keys_but_never_the_key_value(
        self, client, llm, slots_dir, fake_keyring, caplog
    ):
        llm({
            "name": "x", "base_url": PUBLIC_BASE_URL,
            "allow_local": True, "api_key": "zzz",
        })

        with caplog.at_level(logging.WARNING, logger="apps.api_server.routes.system_config"):
            resp = _generate(client)

        assert resp.status_code == 200, resp.text
        dropped = [r.getMessage() for r in caplog.records if "LLM proposal" in r.getMessage()]
        assert len(dropped) == 1
        assert "allow_local" in dropped[0] and "api_key" in dropped[0]
        assert "zzz" not in " ".join(r.getMessage() for r in caplog.records)

    def test_without_save_the_echo_still_carries_neither_key(
        self, client, llm, slots_dir, fake_keyring
    ):
        llm({
            "name": "x", "base_url": PRIVATE_BASE_URL,
            "allow_local": True, "api_key": "zzz",
        })

        resp = _generate(client, save=False)

        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["saved"] is None
        assert "allow_local" not in data["proposal"]
        assert "api_key" not in data["proposal"]
        assert _slots_on_disk(slots_dir) == []


# ── proposal shape ──────────────────────────────────────────────────────────


class TestGenerateProposalShape:
    def test_json_array_is_a_400(self, client, llm, slots_dir, fake_keyring):
        llm([{"name": "x", "base_url": PUBLIC_BASE_URL}])

        resp = _generate(client)

        assert resp.status_code == 400
        assert "JSON object" in resp.json()["detail"]
        assert _slots_on_disk(slots_dir) == []

    def test_missing_base_url_is_a_400(self, client, llm, slots_dir, fake_keyring):
        llm({"name": "x"})

        resp = _generate(client)

        assert resp.status_code == 400
        assert "base_url" in resp.json()["detail"]
        assert _slots_on_disk(slots_dir) == []

    def test_base_url_without_http_is_a_400(self, client, llm, slots_dir, fake_keyring):
        llm({"name": "x", "base_url": "ftp://8.8.8.8"})

        resp = _generate(client)

        assert resp.status_code == 400
        assert _slots_on_disk(slots_dir) == []

    @pytest.mark.parametrize("description", [123, {}, True], ids=["123", "{}", "true"])
    def test_non_string_description_is_a_400(
        self, client, llm, slots_dir, fake_keyring, description
    ):
        # The model may answer a non-string. The description truncation must
        # not slice it (TypeError → 500): ApiSlotRequest refuses it instead.
        llm({"name": "x", "base_url": PUBLIC_BASE_URL, "description": description})

        resp = _generate(client)

        assert resp.status_code == 400
        assert "description" in resp.json()["detail"]
        assert _slots_on_disk(slots_dir) == []

    def test_only_the_documented_fields_reach_the_disk(self, client, llm, slots_dir, fake_keyring):
        llm({
            "name": "x", "base_url": PUBLIC_BASE_URL, "description": "d",
            "headers": {"X-Extra": "1"}, "model": "made-up",
        })

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert set(_slots_on_disk(slots_dir)[0]) == {
            "name", "base_url", "auth_header", "api_key", "auth_scheme", "description",
            "allow_local",
        }

    def test_duplicate_name_gets_the_2_suffix(self, client, llm, slots_dir, fake_keyring):
        created = client.post(CREATE, json={"name": "x", "base_url": PUBLIC_BASE_URL})
        assert created.status_code == 200, created.text
        llm({"name": "x", "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["proposal"]["name"] == "x_2"
        assert [s["name"] for s in _slots_on_disk(slots_dir)] == ["x", "x_2"]


# ── a generated slot never replaces an existing name ────────────────────────


class TestGenerateNeverOverwritesAnExistingSlot:
    def test_x_and_x_2_taken_lands_on_x_3(self, client, llm, slots_dir, fake_keyring):
        for name in ("x", "x_2"):
            created = client.post(CREATE, json={"name": name, "base_url": PUBLIC_BASE_URL})
            assert created.status_code == 200, created.text
        llm({"name": "x", "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["proposal"]["name"] == "x_3"
        assert [s["name"] for s in _slots_on_disk(slots_dir)] == ["x", "x_2", "x_3"]

    def test_user_local_slot_keeps_its_url_flag_and_key(self, client, llm, slots_dir, fake_keyring):
        """x is taken and x_2 is the user's own intranet slot: a generated "x"
        must skip both (land on x_3) and leave x_2 — base_url, allow_local and
        key entry — untouched."""
        created = client.post(CREATE, json={"name": "x", "base_url": PUBLIC_BASE_URL})
        assert created.status_code == 200, created.text
        local_url = "http://127.0.0.1:9/"
        saved = save_slot(
            {"name": "x_2", "base_url": local_url, "allow_local": True, "api_key": "intranet-key"},
            trusted_allow_local=True,
        )
        before = json.loads(_slots_file(slots_dir).read_text(encoding="utf-8"))
        key_entry_before = fake_keyring.get(("SuperSelfAgent", "apislot:x_2"))
        assert saved["allow_local"] is True and key_entry_before == "intranet-key"

        llm({"name": "x", "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["proposal"]["name"] == "x_3"
        after = _slots_on_disk(slots_dir)
        assert [s["name"] for s in after] == ["x", "x_2", "x_3"]
        assert after[:2] == before  # the two pre-existing records, unchanged
        assert after[1]["base_url"] == saved["base_url"] and after[1]["allow_local"] is True
        # the key is still bound to x_2 only — nothing was minted for x_3
        assert fake_keyring[("SuperSelfAgent", "apislot:x_2")] == "intranet-key"
        assert ("SuperSelfAgent", "apislot:x_3") not in fake_keyring
        assert secret_store.get_secret("apislot:x_2") == "intranet-key"

    def test_twenty_taken_names_is_a_400(self, client, llm, slots_dir, fake_keyring):
        # exactly the 20 candidates the endpoint tries: x, x_2 … x_20
        for name in ["x"] + [f"x_{n}" for n in range(2, system_config.SLOT_NAME_ATTEMPTS + 1)]:
            created = client.post(CREATE, json={"name": name, "base_url": PUBLIC_BASE_URL})
            assert created.status_code == 200, created.text
        llm({"name": "x", "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 400
        assert "no free slot name" in resp.json()["detail"]
        assert len(_slots_on_disk(slots_dir)) == system_config.SLOT_NAME_ATTEMPTS

    def test_nineteen_taken_names_lands_on_the_twentieth(
        self, client, llm, slots_dir, fake_keyring
    ):
        # x … x_19 taken → the last candidate, x_20, is still reached
        names = ["x"] + [f"x_{n}" for n in range(2, system_config.SLOT_NAME_ATTEMPTS)]
        for name in names:
            created = client.post(CREATE, json={"name": name, "base_url": PUBLIC_BASE_URL})
            assert created.status_code == 200, created.text
        llm({"name": "x", "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["proposal"]["name"] == f"x_{system_config.SLOT_NAME_ATTEMPTS}"

    def test_suffixed_name_stays_within_the_limit(self, client, llm, slots_dir, fake_keyring):
        long_name = "n" * system_config.SLOT_FIELD_LIMITS["name"]
        created = client.post(CREATE, json={"name": long_name, "base_url": PUBLIC_BASE_URL})
        assert created.status_code == 200, created.text
        llm({"name": long_name, "base_url": PUBLIC_BASE_URL})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        final = resp.json()["data"]["proposal"]["name"]
        assert len(final) <= system_config.SLOT_FIELD_LIMITS["name"]
        assert final.endswith("_2") and {s["name"] for s in _slots_on_disk(slots_dir)} == {
            long_name, final,
        }


# ── field limits ────────────────────────────────────────────────────────────


class TestGenerateFieldLimits:
    def test_limits_match_the_request_model(self):
        limits = system_config.SLOT_FIELD_LIMITS
        for field, info in system_config.ApiSlotRequest.model_fields.items():
            if field in limits:
                max_length = next(
                    (m.max_length for m in info.metadata if hasattr(m, "max_length")), None
                )
                assert max_length == limits[field], field
        assert set(limits) == {
            f for f in system_config.ApiSlotRequest.model_fields if f != "allow_local"
        }

    # save_slot cuts exactly these fields: base_url is never cut (a sliced URL
    # is a broken or different one) and api_key never lands on disk.
    @pytest.mark.parametrize("field", ["name", "auth_header", "auth_scheme", "description"])
    def test_save_slot_cuts_to_the_same_limits(self, slots_dir, fake_keyring, field):
        limit = system_config.SLOT_FIELD_LIMITS[field]
        slot = {"name": "y", "base_url": PUBLIC_BASE_URL}

        saved = save_slot({**slot, field: "a" * limit})
        assert saved[field] == "a" * limit  # at the limit: kept whole

        saved = save_slot({**slot, field: "b" * (limit + 1)})
        assert saved[field] == "b" * limit  # over it: cut to exactly the limit
        assert _slots_on_disk(slots_dir)[-1][field] == "b" * limit

    def test_long_description_is_cut_to_300(self, client, llm, slots_dir, fake_keyring):
        llm({"name": "x", "base_url": PUBLIC_BASE_URL, "description": "d" * 320})

        resp = _generate(client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["proposal"]["description"] == "d" * 300
        assert _slots_on_disk(slots_dir)[0]["description"] == "d" * 300

    @pytest.mark.parametrize("field", ["auth_header", "auth_scheme", "base_url", "name"])
    def test_other_overlong_fields_are_a_400(self, client, llm, slots_dir, fake_keyring, field):
        limit = system_config.SLOT_FIELD_LIMITS[field]
        llm({"name": "x", "base_url": PUBLIC_BASE_URL, field: "a" * (limit + 1)})

        resp = _generate(client)

        assert resp.status_code == 400
        assert field in resp.json()["detail"]
        assert _slots_on_disk(slots_dir) == []


# ── save_slot trust flag ────────────────────────────────────────────────────


class TestSaveSlotTrust:
    def test_allow_local_needs_the_trusted_flag(self, slots_dir, fake_keyring):
        slot = {"name": "y", "base_url": PRIVATE_BASE_URL, "allow_local": True}

        with pytest.raises(ValueError):
            save_slot(slot)
        assert _slots_on_disk(slots_dir) == []

        assert save_slot(slot, trusted_allow_local=True)["allow_local"] is True
        assert [(s["name"], s["allow_local"]) for s in _slots_on_disk(slots_dir)] == [("y", True)]

    def test_explicit_create_endpoint_may_opt_in(self, client, slots_dir, fake_keyring):
        resp = client.post(
            CREATE, json={"name": "z", "base_url": PRIVATE_BASE_URL, "allow_local": True}
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["allow_local"] is True
        assert [(s["name"], s["allow_local"]) for s in _slots_on_disk(slots_dir)] == [("z", True)]

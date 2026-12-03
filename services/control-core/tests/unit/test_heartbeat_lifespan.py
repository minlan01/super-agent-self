"""Heartbeat thread lifecycle driven by the FastAPI lifespan (C1/A3′).

The lifespan starts the heartbeat thread on startup unless
``heartbeat.json`` says ``enabled: false``, and stops it on shutdown.
These tests point ``ZCODE_DATA_DIR`` at a temp dir so the heartbeat
state file never touches the developer's real one, and reset the
module-level singleton so the lifespan sees the isolated service.
"""

import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def isolated_heartbeat(monkeypatch, tmp_path):
    """Fresh HeartbeatService bound to a temp heartbeat.json."""
    import packages.kernel.heartbeat as hb

    monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(hb, "_service", None)
    yield hb
    if hb._service is not None:
        hb._service.stop()  # safety net if a test fails before TestClient exits


def test_lifespan_starts_heartbeat_when_enabled(isolated_heartbeat):
    from apps.api_server.main import app

    with TestClient(app):
        svc = isolated_heartbeat.get_heartbeat_service()
        assert svc.status()["running"] is True
    # after TestClient exit the lifespan must have stopped the thread
    assert isolated_heartbeat.get_heartbeat_service().status()["running"] is False


def test_lifespan_skips_heartbeat_when_disabled(isolated_heartbeat, tmp_path):
    (tmp_path / "heartbeat.json").write_text(
        json.dumps({"enabled": False}), encoding="utf-8"
    )
    from apps.api_server.main import app

    with TestClient(app):
        svc = isolated_heartbeat.get_heartbeat_service()
        assert svc.status()["enabled"] is False
        assert svc.status()["running"] is False


def test_stop_then_start_restarts_thread(isolated_heartbeat):
    svc = isolated_heartbeat.get_heartbeat_service()
    svc.start()
    first = svc._thread
    svc.start()  # idempotent while the thread is alive
    assert svc._thread is first
    assert svc.status()["running"] is True

    svc.stop()
    assert svc.status()["running"] is False

    svc.start()  # restartable after stop
    assert svc.status()["running"] is True
    svc.stop()
    assert svc.status()["running"] is False


def test_lifespan_survives_corrupt_state_file(isolated_heartbeat, tmp_path):
    (tmp_path / "heartbeat.json").write_text(
        json.dumps({"enabled": "yes", "interval_min": "abc"}), encoding="utf-8"
    )
    from apps.api_server.main import app

    with TestClient(app):  # startup must not raise on the corrupt state
        svc = isolated_heartbeat.get_heartbeat_service()
        st = svc.status()
        assert st["enabled"] is True  # corrupt file → defaults
        assert st["running"] is True


def test_configure_disabled_stops_thread(isolated_heartbeat):
    svc = isolated_heartbeat.get_heartbeat_service()
    svc.start()
    assert svc.status()["running"] is True

    st = svc.configure(enabled=False)
    assert st["enabled"] is False
    assert svc.status()["running"] is False

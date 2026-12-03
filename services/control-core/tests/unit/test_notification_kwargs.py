"""Guard tests: notification callers must pass ``type=``, never ``ntype=``.

``NotificationService.create()`` takes ``type``; an ``ntype=`` keyword raises
TypeError, which callers swallow as debug logs, so notifications silently
disappear while the caller keeps believing delivery succeeded.

Two guards:

1. structural — AST scan over first-party sources asserting no call site
   passes an ``ntype=`` keyword argument (virtualenvs excluded).
2. runtime — heartbeat / cron scheduler notification entry points run with
   the real singleton's ``create`` patched, asserting the mock is called
   with ``type=`` and never ``ntype=``.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
CORE_ROOT = Path(__file__).resolve().parents[2]

_SKIP_PARTS = {"__pycache__", "site-packages"}
_SCAN_DIRS = (
    CORE_ROOT / "packages",
    CORE_ROOT / "apps",
    CORE_ROOT / "scripts",
    REPO_ROOT / "apps",
    REPO_ROOT / "scripts",
)


def _first_party_py_files():
    for base in _SCAN_DIRS:
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            parts = set(path.relative_to(base).parts)
            if any(p.startswith(".venv") or p in _SKIP_PARTS for p in parts):
                continue
            yield path


def _ntype_keyword_sites() -> set[tuple[str, int]]:
    """Return {(relpath, lineno)} of every ``ntype=`` keyword argument."""
    sites: set[tuple[str, int]] = set()
    for path in _first_party_py_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "ntype":
                sites.add((path.relative_to(REPO_ROOT).as_posix(), node.lineno))
    return sites


def test_no_ntype_keyword_in_first_party_sources():
    offenders = sorted(_ntype_keyword_sites())
    assert offenders == [], (
        "notification_service.create() takes type=, not ntype=; "
        f"offending call sites: {offenders}"
    )


def test_heartbeat_notify_passes_type_keyword(monkeypatch):
    from packages.kernel.heartbeat import HeartbeatService
    from packages.notification.notification_service import notification_service

    captured: dict = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(notification_service, "create", fake_create)
    HeartbeatService._notify("kwargs guard probe")
    assert captured, "heartbeat._notify() never reached notification_service.create()"
    assert captured.get("type") == "info"
    assert "ntype" not in captured


def test_scheduler_deliver_passes_type_keyword(monkeypatch):
    from packages.cron.scheduler import CronScheduler
    from packages.notification.notification_service import notification_service

    captured: dict = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(notification_service, "create", fake_create)
    # _deliver() does not touch self; call it unbound to keep the test minimal.
    CronScheduler._deliver(None, job=None, success=False, message="kwargs guard probe")
    assert captured, "scheduler._deliver() never reached notification_service.create()"
    assert captured.get("type") == "warning"
    assert "ntype" not in captured

"""Guard tests: approval votes may only originate from the desktop UI chain.

The production vote path is exactly one: desktop UI approvals module ->
Tauri shell -> named pipe (peer-PID + DACL) -> sidecar HTTP proxy (which
injects ``X-Zcode-Sidecar-Token``) -> ``SidecarTokenGate`` -> the
gateway_approvals route -> ``ApprovalService.cast_vote``.  No in-process
caller may bypass that chain.

Two guards here:

1. structural — AST scan over first-party sources asserting every
   ``.cast_vote(`` call site lives in the whitelist (the gateway-approvals
   route; ``agents.py``, which votes on ``AgentBus`` consensus — a
   different service; and the two service modules' own internal calls).
2. runtime — ``SidecarTokenGate`` sits on the sidecar HTTP runtime, outside
   the FastAPI app, so ordinary TestClient tests bypass it.  Wrap it
   directly and assert vote requests without/wrong token get 401 while a
   correctly tokened request reaches the wrapped app.

Self-approval semantics (personal + quorum=1 lets the requester approve,
otherwise 403) are already pinned by
``tests/unit/test_gateway_approvals_api.py::test_self_approve_personal_200``
and ``::test_self_approve_rejected_403``; this module does not repeat them.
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

# ``gateway_approvals.py`` votes on ApprovalService; ``agents.py`` votes on
# AgentBus (consensus quorum, a different service); the two service modules
# themselves may call their own ``cast_vote`` internally.
_CAST_VOTE_WHITELIST = {
    "apps/api_server/routes/gateway_approvals.py",
    "apps/api_server/routes/agents.py",
    "packages/approval/approval_service.py",
    "packages/agent_core/agent_bus.py",
}

_VOTE_PATH = "/api/v1/gateway-approvals/approval-probe/vote"


def _first_party_py_files():
    for base in _SCAN_DIRS:
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            parts = set(path.relative_to(base).parts)
            if any(p.startswith(".venv") or p in _SKIP_PARTS for p in parts):
                continue
            yield path


def _path_keys(path: Path) -> tuple[str, ...]:
    """Whitelist keys for a file, relative to repo root and core root."""
    keys = [path.relative_to(REPO_ROOT).as_posix()]
    try:
        keys.append(path.relative_to(CORE_ROOT).as_posix())
    except ValueError:
        pass
    return tuple(keys)


def _cast_vote_call_sites() -> set[tuple[str, int]]:
    """Return {(repo-relpath, lineno)} of every ``.cast_vote(`` call."""
    sites: set[tuple[str, int]] = set()
    for path in _first_party_py_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "cast_vote"
            ):
                sites.add((path.relative_to(REPO_ROOT).as_posix(), node.lineno))
    return sites


def test_cast_vote_call_sites_only_in_whitelisted_files():
    offenders = sorted(
        (relpath, lineno)
        for relpath, lineno in _cast_vote_call_sites()
        if not set(_path_keys(REPO_ROOT / relpath)) & _CAST_VOTE_WHITELIST
    )
    assert offenders == [], (
        "ApprovalService.cast_vote is only reachable via the desktop-UI "
        f"approval route; unexpected call sites: {offenders}"
    )


class _TokenProbeApp:
    """Minimal ASGI app recording the scopes the gate forwards to it."""

    def __init__(self) -> None:
        self.scopes: list[dict] = []

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope)
        body = b'{"ok": true}'
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def test_vote_endpoint_requires_sidecar_token():
    from fastapi.testclient import TestClient

    from packages.platform.windows.sidecar_host import HTTP_HEADER, SidecarTokenGate

    token = "unit-test-sidecar-token"
    inner = _TokenProbeApp()
    client = TestClient(SidecarTokenGate(inner, token))

    missing = client.post(_VOTE_PATH, json={"decision": "approve"})
    assert missing.status_code == 401
    assert "sidecar token" in missing.text
    assert not inner.scopes

    wrong = client.post(_VOTE_PATH, json={"decision": "approve"}, headers={HTTP_HEADER: "not-the-token"})
    assert wrong.status_code == 401
    assert "sidecar token" in wrong.text
    assert not inner.scopes

    good = client.post(_VOTE_PATH, json={"decision": "approve"}, headers={HTTP_HEADER: token})
    assert good.status_code == 200
    assert len(inner.scopes) == 1
    assert inner.scopes[0]["path"] == _VOTE_PATH

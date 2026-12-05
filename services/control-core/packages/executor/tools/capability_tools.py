"""Local Agent Delegate + API Slots (D2 + D6, one file — both are
"extend the agent with external capabilities" tools).

D2 (BaiLongma detector pattern): detect coding-agent CLIs on this machine
and delegate a task to them. HIGH risk — always requires approval.

D6 (BaiLongma api-slots pattern): call any REST API the user registered
as a "slot" (base_url + auth header + key + doc note). Slots are managed
via /api/v1/system/api-slots; the tool itself is a thin generic caller.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

# ── D2: local agent delegation ──────────────────────────────────────

# CLI agents we know how to invoke non-interactively: name -> arg prefix
_AGENT_COMMANDS: dict[str, list[str]] = {
    "claude": ["claude", "-p"],
    "codex": ["codex", "exec"],
    "gemini": ["gemini", "-p"],
    "aider": ["aider", "--message"],
    "cursor-agent": ["cursor-agent", "-p"],
}


def detect_local_agents() -> list[dict[str, Any]]:
    out = []
    for name, cmd in _AGENT_COMMANDS.items():
        if shutil.which(cmd[0]):
            out.append({"agent": name, "command": cmd[0]})
    return out


def _delegate_local_check_fn(args: dict[str, Any]) -> tuple[bool, str]:
    """Pre-execution parameter check for agent.delegate_local.

    check_fn sees only the raw args (no context), so it validates shape and
    the CLI whitelist here — PATH/availability stays in execute().  The
    ``""``/``list``/``?`` sentinels are the tool's documented discovery mode
    and pass without a task.  A non-integer ``timeout`` used to raise an
    uncaught ValueError at ``int()`` in execute() — rejected here instead.
    An explicit ``timeout: null`` enters the check too (``"timeout" in
    args``, not ``is not None``).  Defense in depth: execute() now tolerates
    a null timeout by falling back to the default, but the check still
    rejects it by type so the schema contract stays "integer".
    """
    # default "" (not None) matches execute() — a missing agent is the
    # documented discovery mode; an explicit null is still rejected below
    agent = args.get("agent", "")
    if not isinstance(agent, str):
        return False, "agent must be a string"
    agent = agent.strip().lower()
    if agent in ("", "list", "?"):
        return True, ""
    if agent not in _AGENT_COMMANDS:
        return False, (
            f"agent '{agent}' is not a known local agent "
            f"(one of: {', '.join(_AGENT_COMMANDS)})"
        )
    task = args.get("task")
    if not isinstance(task, str):
        return False, "task must be a string"
    if not task.strip():
        return False, "task is required"
    if "\x00" in task:
        # NUL flows into the subprocess argv: Windows silently truncates the
        # command line at it, POSIX raises an uncaught ValueError in exec
        return False, "task must not contain NUL"
    if re.match(r"^--?[A-Za-z]", task.strip()):
        # task is appended as the final argv element: a first word shaped
        # like a CLI option would be consumed by the delegate's own flag
        # parser.  A dash followed by whitespace ("- do X") is a plain
        # Markdown-style prompt and stays legal.
        return False, "task must not start with a command-line option"
    if len(task) > 8000:
        return False, "task is too long (max 8000 characters)"
    timeout = args.get("timeout")
    if "timeout" in args:
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            return False, "timeout must be an integer number of seconds"
        if not 10 <= timeout <= 900:
            return False, "timeout must be between 10 and 900 seconds"
    return True, ""


@tool_registry.register(
    category="agent",
    risk_level="high",
    emoji="🤝",
    check_fn=_delegate_local_check_fn,
    params_schema={
        "type": "object",
        # ``task`` is NOT listed: the router enforces schema ``required``
        # before dispatch, and discovery mode (agent missing/""/list/"?")
        # never reads a task — listing it here would kill discovery in
        # production
        "required": ["agent"],
        "properties": {
            "agent": {"type": "string", "description": "One of the detected agents, e.g. 'claude'"},
            "task": {
                "type": "string",
                "description": (
                    "Self-contained task prompt for the agent, required unless "
                    "agent is 'list' or '?' (max 8000 characters)"
                ),
            },
            "timeout": {"type": "integer", "description": "Seconds (default 300, min 10, max 900)"},
        },
    },
)
class LocalAgentDelegateTool(ToolBase):
    """Delegate a self-contained task to a coding-agent CLI on this machine."""

    name = "agent.delegate_local"
    description = (
        "Delegate a task to a coding-agent CLI installed on this machine "
        "(claude/codex/gemini/aider...). The task prompt must be fully "
        "self-contained. Check available agents first by calling with "
        "agent='list'."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        agent = str(args.get("agent", "")).strip().lower()
        if agent in ("", "list", "?"):
            found = detect_local_agents()
            if not found:
                return ToolResult(
                    success=True,
                    output="No known coding-agent CLIs found in PATH "
                           "(claude/codex/gemini/aider).",
                )
            return ToolResult(
                success=True,
                output="Available local agents: " + ", ".join(a["agent"] for a in found),
            )
        task = str(args.get("task", "")).strip()
        if not task:
            return ToolResult(success=False, error="task is required")
        if "\x00" in task:
            # NUL flows into the subprocess argv: Windows silently truncates
            # the command line at it, POSIX raises an uncaught ValueError
            return ToolResult(success=False, error="task must not contain NUL")
        if re.match(r"^--?[A-Za-z]", task):
            # task is appended as the final argv element: a first word shaped
            # like a CLI option would be consumed by the delegate's own flag
            # parser; "- do X" (dash + whitespace) stays legal
            return ToolResult(
                success=False,
                error="task must not start with a command-line option",
            )
        if agent not in _AGENT_COMMANDS or not shutil.which(_AGENT_COMMANDS[agent][0]):
            return ToolResult(success=False, error=f"agent '{agent}' not found in PATH")
        # raw may be None when the key is present with an explicit null
        raw_timeout = args.get("timeout")
        timeout = min(max(int(raw_timeout if raw_timeout is not None else 300), 10), 900)

        cmd = [*_AGENT_COMMANDS[agent], task]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=context.workspace_root,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            # S4: kill the orphan process before returning
            proc.kill()
            await proc.wait()
            return ToolResult(
                success=False, error=f"{agent} timed out after {timeout}s (process killed)"
            )
        except FileNotFoundError:
            return ToolResult(success=False, error=f"{agent} executable not found")
        text = out.decode("utf-8", errors="replace")[-6000:]
        return ToolResult(
            success=proc.returncode == 0,
            output=f"[{agent}] {text}",
            error=None if proc.returncode == 0 else f"exit {proc.returncode}",
        )


# ── D6: API capability slots ────────────────────────────────────────


def _slots_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "api_slots.json"


def _secret_key(name: str) -> str:
    return f"apislot:{name}"


def list_slots() -> list[dict[str, Any]]:
    """Slots with plaintext keys migrated into the secret store (F2-4)."""
    try:
        data = json.loads(_slots_path().read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    migrated = False
    from packages.security import secret_store

    for s in data:
        plain = s.get("api_key")
        if plain:
            secret_store.set_secret(_secret_key(s["name"]), str(plain))
            s["api_key"] = ""
            migrated = True
    if migrated:
        try:
            _slots_path().write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
    return data


def save_slot(slot: dict[str, Any], *, trusted_allow_local: bool = False) -> dict[str, Any]:
    # Limits live next to ApiSlotRequest; imported here (lazily, like the
    # other imports in this module) so there is one number per field.
    from apps.api_server.routes.system_config import SLOT_FIELD_LIMITS
    from packages.security import secret_store

    # allow_local only takes effect for a caller that speaks for the user
    # (the explicit POST /api-slots). Model-influenced callers (the generate
    # endpoint) must not be able to opt a slot out of the SSRF gate.
    allow_local = bool(slot.get("allow_local", False)) and trusted_allow_local
    base_url = str(slot["base_url"]).rstrip("/")
    if not allow_local:
        # P2 (batch 19): SSRF gate at registration — an LLM-extracted or
        # pasted base_url pointing at internal/loopback space must be an
        # explicit opt-in, never a silent default.
        from packages.policy.ssrf_guard import validate_url_fast

        ok, why = validate_url_fast(base_url)
        if not ok:
            raise ValueError(
                f"base_url not allowed ({why}). 内网/本地地址需勾选 allow_local "
                "显式放行。"
            )
    slots = [s for s in list_slots() if s.get("name") != slot["name"]]
    lim = SLOT_FIELD_LIMITS
    safe = {
        "name": str(slot["name"])[: lim["name"]],
        "base_url": base_url,
        "auth_header": str(slot.get("auth_header") or "Authorization")[: lim["auth_header"]],
        "api_key": "",  # never on disk — goes to the credential manager
        "auth_scheme": str(slot.get("auth_scheme") or "Bearer ")[: lim["auth_scheme"]],
        "description": str(slot.get("description") or "")[: lim["description"]],
        "allow_local": allow_local,
    }
    key = str(slot.get("api_key") or "")
    if key:
        secret_store.set_secret(_secret_key(safe["name"]), key)
    slots.append(safe)
    p = _slots_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(slots, ensure_ascii=False, indent=2), encoding="utf-8")
    return safe


def get_slot_key(name: str) -> str:
    from packages.security import secret_store

    return secret_store.get_secret(_secret_key(name)) or ""


def delete_slot(name: str) -> bool:
    from packages.security import secret_store

    slots = list_slots()
    remaining = [s for s in slots if s.get("name") != name]
    if len(remaining) == len(slots):
        return False
    _slots_path().write_text(json.dumps(remaining, ensure_ascii=False, indent=2), encoding="utf-8")
    secret_store.delete_secret(_secret_key(name))
    return True


@tool_registry.register(
    category="web",
    risk_level="medium",
    emoji="🔌",
    params_schema={
        "type": "object",
        "required": ["slot", "method", "path"],
        "properties": {
            "slot": {"type": "string", "description": "Registered slot name"},
            "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE", "PATCH"]},
            "path": {"type": "string", "description": "URL path after the base_url, e.g. /v1/chat"},
            "body": {"type": "object", "description": "Optional JSON body"},
            "query": {"type": "object", "description": "Optional query params"},
        },
    },
)
class ApiCallTool(ToolBase):
    """Call a user-registered REST API slot (docs+key turned into a tool)."""

    name = "api.call"
    description = (
        "Call a REST API the user registered as a slot. Use slot='list' to "
        "see registered slots with their descriptions, then pick the right "
        "method/path. JSON body goes in 'body'."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        slot_name = str(args.get("slot", "")).strip()
        slots = list_slots()
        if slot_name in ("", "list"):
            if not slots:
                return ToolResult(success=True, output="No API slots registered.")
            lines = ["Registered API slots:"]
            for s in slots:
                lines.append(f"- {s['name']}: {s.get('description') or s['base_url']}")
            return ToolResult(success=True, output="\n".join(lines))
        slot = next((s for s in slots if s.get("name") == slot_name), None)
        if slot is None:
            return ToolResult(success=False, error=f"unknown slot '{slot_name}' (use list)")

        method = str(args.get("method", "GET")).upper()
        path = str(args.get("path", "")).lstrip("/")
        url = f"{slot['base_url']}/{path}"
        # P2 (batch 19): SSRF gate at call time. api.call bypassed every URL
        # check before (safe_execute only covers web/browser categories and
        # this tool builds its URL from slot base_url + model-chosen path).
        if not slot.get("allow_local"):
            from packages.policy.ssrf_guard import validate_url

            ok, why = validate_url(url)
            if not ok:
                return ToolResult(
                    success=False,
                    error=f"URL blocked by SSRF guard: {why} "
                          "(本地/内网 API 需在能力设置里为该槽位勾选 allow_local)",
                )
        headers: dict[str, str] = {"Accept": "application/json"}
        api_key = get_slot_key(slot_name)  # F2-4: from credential manager
        if api_key:
            headers[slot.get("auth_header") or "Authorization"] = (
                f"{slot.get('auth_scheme') or 'Bearer '}{api_key}"
            )

        import httpx

        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.request(
                    method, url,
                    headers=headers,
                    json=args.get("body") if isinstance(args.get("body"), dict) else None,
                    params=args.get("query") if isinstance(args.get("query"), dict) else None,
                )
        except Exception as e:
            return ToolResult(success=False, error=f"request failed: {e}")
        text = resp.text[:6000]
        return ToolResult(
            success=200 <= resp.status_code < 300,
            output=f"HTTP {resp.status_code}\n{text}",
            error=None if resp.status_code < 300 else f"HTTP {resp.status_code}",
        )

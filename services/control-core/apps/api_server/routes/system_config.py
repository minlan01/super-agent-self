"""System config endpoints — skills, sandbox whitelist, and scheduled tasks.

GET  /api/v1/system/skills        → list available skills
GET  /api/v1/system/sandbox       → sandbox whitelist status
POST /api/v1/system/sandbox       ← {"paths": [...]} to update whitelist
GET  /api/v1/system/schedule      → list scheduled jobs
POST /api/v1/system/schedule      ← {"goal": "...", "when": "..."} to create
DELETE /api/v1/system/schedule/{id} → cancel a job
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ValidationError

from apps.api_server.dependencies import require_admin, require_system_access

logger = logging.getLogger(__name__)
# Router-wide RBAC gate (GET → system:read, other methods → system:write; /estop
# only needs a login — see require_system_access). The sandbox, autostart,
# restore, shell and the 15 unused system endpoints add require_admin on top.
router = APIRouter(dependencies=[Depends(require_system_access())])


def _get_data_dir() -> str:
    data_dir = os.environ.get("ZCODE_DATA_DIR")
    if not data_dir:
        raise HTTPException(status_code=503, detail="ZCODE_DATA_DIR not set")
    return data_dir


# ── Skills ───────────────────────────────────────────────────────

@router.get("/skills")
async def list_skills():
    """List all available skills."""
    from packages.skills.skill_loader import SkillLoader

    loader = SkillLoader(_get_data_dir())
    return {"skills": loader.list_skills()}


@router.post("/skills")
async def create_skill(body: dict):
    """Create a new skill from /learn or user creation."""
    from packages.skills.skill_loader import SkillLoader

    name = body.get("name", "")
    description = body.get("description", "")
    content = body.get("content", "")

    if not name or not content:
        raise HTTPException(status_code=400, detail="name and content are required")

    loader = SkillLoader(_get_data_dir())
    ok = loader.create_skill(name, description, content)
    return {"created": ok, "name": name}


# ── Sandbox ──────────────────────────────────────────────────────

@router.get("/sandbox")
async def get_sandbox_status():
    """Get current sandbox whitelist status."""
    from packages.security.sandbox_whitelist import SandboxWhitelist

    sandbox = SandboxWhitelist(_get_data_dir())
    return sandbox.status()


class SandboxUpdateRequest(BaseModel):
    paths: list[str] = Field(..., min_length=0, max_length=20)


@router.post("/sandbox", dependencies=[Depends(require_admin())])
async def update_sandbox(body: SandboxUpdateRequest):
    """Update the sandbox whitelist."""
    from packages.security.sandbox_whitelist import SandboxWhitelist

    sandbox = SandboxWhitelist(_get_data_dir())
    result = sandbox.save(body.paths)
    return result


# ── Scheduled Tasks ──────────────────────────────────────────────

def _get_job_store():
    from pathlib import Path

    from packages.cron.jobs import JobStore

    jobs_path = Path(_get_data_dir()) / "cron" / "jobs.json"
    jobs_path.parent.mkdir(parents=True, exist_ok=True)
    return JobStore(str(jobs_path))


@router.get("/schedule")
async def list_scheduled_jobs():
    """List all scheduled jobs."""
    store = _get_job_store()
    jobs = store.list_jobs()
    return {
        "jobs": [
            {
                "id": j.id,
                "name": j.name,
                "goal": j.goal,
                "schedule": j.schedule,
                "enabled": j.enabled,
                "next_run": j.next_run_at.isoformat() if j.next_run_at else None,
                "last_run": j.last_run_at.isoformat() if j.last_run_at else None,
            }
            for j in jobs
        ]
    }


class ScheduleCreateRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=500)
    when: str = Field(..., description="Schedule string: 'every 60m', 'at 2026-01-01 09:00', or 'cron 0 9 * * *'")
    name: str = ""


@router.post("/schedule")
async def create_scheduled_job(body: ScheduleCreateRequest):
    """Create a scheduled job."""
    from packages.cron.jobs import CronJob

    store = _get_job_store()
    try:
        job = CronJob(
            name=body.name or body.goal[:50],
            schedule=body.when,
            goal=body.goal,
            edition="personal",
        )
        store.add_job(job)
        return {"created": True, "job": job.to_dict()}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create job: {e}")


@router.delete("/schedule/{job_id}")
async def delete_scheduled_job(job_id: str):
    """Cancel a scheduled job."""
    store = _get_job_store()
    ok = store.delete_job(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"deleted": True}


# ── Daemon (C2: logon autostart, always-on assistant) ────────────────


class DaemonRequest(BaseModel):
    action: str = Field(..., pattern=r"^(install|remove)$")
    command: str | None = Field(None, max_length=1000)


@router.get("/daemon", dependencies=[Depends(require_admin())])
async def daemon_status_endpoint():
    """Autostart status (HKCU Run key — no administrator required)."""
    from packages.platform.windows.daemon import daemon_status, is_app_running

    return {"success": True, "data": {**daemon_status(), "app_running": is_app_running()}}


@router.post("/daemon", dependencies=[Depends(require_admin())])
async def daemon_action(body: DaemonRequest):
    """Install/remove logon autostart. Installing is a user decision —
    the packaged app EXE is used when present, else the web-test server."""
    from packages.platform.windows import daemon as daemon_mod

    try:
        if body.action == "install":
            data = daemon_mod.install_daemon(body.command)
        else:
            data = daemon_mod.remove_daemon()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logging.getLogger(__name__).info("daemon %s → %s", body.action, data)
    return {"success": True, "data": data}


# ── Heartbeat (C1: autonomous idle pulse with anti-harassment) ───────


class HeartbeatRequest(BaseModel):
    enabled: bool | None = None
    interval_min: int | None = Field(None, ge=1, le=1440)
    run_now: bool = False


@router.get("/heartbeat")
async def heartbeat_status():
    from packages.kernel.heartbeat import get_heartbeat_service

    svc = get_heartbeat_service()
    return {"success": True, "data": svc.status()}


@router.post("/heartbeat")
async def heartbeat_action(body: HeartbeatRequest):
    from packages.kernel.heartbeat import get_heartbeat_service

    svc = get_heartbeat_service()
    data = svc.configure(enabled=body.enabled, interval_min=body.interval_min)
    if body.run_now:
        data["beat"] = svc.beat(force=True)
    return {"success": True, "data": data}


# ── API capability slots (D6) ────────────────────────────────────────

# Length limits of a slot's fields — the single source for ApiSlotRequest,
# save_slot and the generate endpoint (tests pin the three together).
SLOT_FIELD_LIMITS: dict[str, int] = {
    "name": 50,
    "base_url": 500,
    "auth_header": 60,
    "auth_scheme": 20,
    "api_key": 500,
    "description": 300,
}
# How many names (x, x_2, x_3 ...) the generate endpoint tries before giving
# up: every one of them may already belong to a slot the user registered.
SLOT_NAME_ATTEMPTS = 20


class ApiSlotRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=SLOT_FIELD_LIMITS["name"])
    base_url: str = Field(..., max_length=SLOT_FIELD_LIMITS["base_url"])
    auth_header: str | None = Field(None, max_length=SLOT_FIELD_LIMITS["auth_header"])
    auth_scheme: str | None = Field(None, max_length=SLOT_FIELD_LIMITS["auth_scheme"])
    api_key: str | None = Field(None, max_length=SLOT_FIELD_LIMITS["api_key"])
    description: str | None = Field(None, max_length=SLOT_FIELD_LIMITS["description"])


    # P2 (batch 19): explicit opt-in for loopback/private base_urls (SSRF gate)
    allow_local: bool = False


# What an LLM proposal may contribute to a slot (api-slots/generate). api_key
# and allow_local are deliberately absent — see api_slots_generate.
_SLOT_PROPOSAL_FIELDS = ("name", "base_url", "auth_header", "auth_scheme", "description")


def _unused_slot_name(name: str, taken: set[str]) -> str:
    """``name`` if free, else ``name_2``, ``name_3`` … — the first one not in
    ``taken``.

    A generated slot must never land on an existing name: save_slot replaces
    the slot of that name, so the old entry's key (stored under
    ``apislot:<name>``) would silently be sent to the model-chosen base_url.
    Every candidate stays within the name limit.
    """
    for attempt in range(1, SLOT_NAME_ATTEMPTS + 1):
        # attempt 1 → "x", attempt 2 → "x_2", … attempt 20 → "x_20"
        suffix = "" if attempt == 1 else f"_{attempt}"
        candidate = name[: SLOT_FIELD_LIMITS["name"] - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
    raise ValueError(f"no free slot name within {SLOT_NAME_ATTEMPTS} attempts for '{name}'")


@router.get("/api-slots")
async def api_slots_list():
    from packages.executor.tools.capability_tools import list_slots

    slots = [
        {k: v for k, v in s.items() if k != "api_key"} for s in list_slots()
    ]  # never echo keys back
    return {"success": True, "data": slots}


@router.post("/api-slots")
async def api_slots_create(body: ApiSlotRequest):
    from packages.executor.tools.capability_tools import save_slot

    try:
        # The user's own registration — the only path allowed to opt a slot
        # out of the SSRF gate with allow_local.
        slot = save_slot(body.model_dump(), trusted_allow_local=True)
    except ValueError as e:  # P2: SSRF gate at registration
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": {k: v for k, v in slot.items() if k != "api_key"}}


@router.delete("/api-slots/{name}")
async def api_slots_delete(name: str):
    from packages.executor.tools.capability_tools import delete_slot

    if not delete_slot(name):
        raise HTTPException(status_code=404, detail="Slot not found")
    return {"success": True, "data": {"deleted": name}}


class ApiSlotGenerateRequest(BaseModel):
    doc: str = Field(..., min_length=20, max_length=20000)
    save: bool = False


@router.post("/api-slots/generate")
async def api_slots_generate(body: ApiSlotGenerateRequest):
    """F2-5: LLM parses an API doc into a slot proposal (optionally saves).

    The key is NOT extracted — the user fills it separately. allow_local is
    never taken from the proposal either: a generated slot can only opt out
    of the SSRF gate through the explicit POST /api-slots."""
    from packages.executor.tools.capability_tools import list_slots, save_slot

    try:
        from apps.api_server.dependencies import get_provider_router
        from packages.llm_gateway.base import LLMMessage
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"provider router unavailable: {exc}")

    prompt = (
        "Extract an API configuration from the documentation below. "
        'Reply with ONLY a JSON object: {"name": snake_case_short_name, '
        '"base_url": "https://...", "auth_header": "Authorization", '
        '"auth_scheme": "Bearer ", "description": "one-line what this API does"}. '
        "name: 3-30 chars lowercase snake_case. auth_scheme stays 'Bearer ' "
        "unless the doc says otherwise (e.g. 'Basic ', '').\n\n---\n" + body.doc[:18000]
    )
    router = get_provider_router()
    try:
        resp = await router.generate_json([
            LLMMessage(role="system", content="You extract API configs. JSON only."),
            LLMMessage(role="user", content=prompt),
        ])
        import json as _json

        text = resp.content.strip()
        if text.startswith("```"):
            text = "\n".join(l for l in text.splitlines() if not l.startswith("```"))
        proposal = _json.loads(text)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM extraction failed: {exc}")

    if not isinstance(proposal, dict):
        raise HTTPException(
            status_code=400,
            detail=f"invalid proposal: expected a JSON object, got {type(proposal).__name__}",
        )
    dropped = [key for key in ("allow_local", "api_key") if key in proposal]
    if dropped:
        # Key names only — an api_key value may be a real secret.
        logger.warning("api-slots/generate: ignoring %s from LLM proposal", ", ".join(dropped))

    # The proposal is model output: only the documented fields are taken and
    # allow_local keeps its False default. Only description is truncated to
    # its limit (as before) — an over-long auth_header or name is refused,
    # never silently cut into a broken header or a different identity.
    proposal_fields = {key: proposal.get(key) for key in _SLOT_PROPOSAL_FIELDS}
    # isinstance, not `is not None`: a non-string description (123, {}, true)
    # is not sliced here — ApiSlotRequest refuses it with a 400.
    if isinstance(proposal_fields["description"], str):
        proposal_fields["description"] = proposal_fields["description"][
            : SLOT_FIELD_LIMITS["description"]
        ]
    try:
        slot_body = ApiSlotRequest.model_validate(proposal_fields)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise HTTPException(status_code=400, detail=f"invalid proposal: {problems}") from exc
    slot_data = slot_body.model_dump()
    if not slot_data["base_url"].startswith("http"):
        raise HTTPException(
            status_code=400, detail="invalid proposal: base_url must start with http"
        )
    try:
        slot_data["name"] = _unused_slot_name(slot_data["name"], {s["name"] for s in list_slots()})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    saved = None
    if body.save:
        try:
            saved = save_slot(slot_data)
        except ValueError as e:  # P2: SSRF gate at registration
            raise HTTPException(status_code=400, detail=str(e))
    proposal_out = {k: v for k, v in slot_data.items() if k not in ("api_key", "allow_local")}
    return {"success": True, "data": {"proposal": proposal_out, "saved": saved}}


# ── Rollouts (D3: task event archive) ────────────────────────────────


@router.get("/rollouts")
async def rollouts_list():
    from packages.kernel.rollout import find_interrupted, list_rollouts

    return {"success": True, "data": {
        "rollouts": list_rollouts(),
        "interrupted": find_interrupted(),
    }}


@router.get("/rollouts/{task_id}")
async def rollout_detail(task_id: str):
    from packages.kernel.rollout import read

    events = read(task_id)
    if not events:
        raise HTTPException(status_code=404, detail="Rollout not found")
    return {"success": True, "data": events}


# ── Plugins (D5: self-extension with approval gate) ──────────────────


class PluginRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    approved: bool = True


@router.get("/plugins", dependencies=[Depends(require_admin())])
async def plugins_list():
    from packages.kernel.plugin_loader import load_approved, scan_plugins

    load_approved()  # idempotent: picks up newly approved
    return {"success": True, "data": scan_plugins()}


@router.post("/plugins", dependencies=[Depends(require_admin())])
async def plugins_action(body: PluginRequest):
    from packages.kernel.plugin_loader import approve, load_approved, scan_plugins

    approve(body.name, body.approved)
    loaded = load_approved() if body.approved else []
    return {"success": True, "data": {
        "plugins": scan_plugins(),
        **({"just_loaded": loaded} if loaded else {}),
    }}


# ── Telegram channel (B5) ────────────────────────────────────────────


class TelegramRequest(BaseModel):
    bot_token: str | None = Field(None, max_length=200)
    action: str | None = Field(None, pattern=r"^(start|pairing_code)$")


@router.get("/telegram")
async def telegram_status():
    from packages.channels.telegram_channel import get_telegram_channel

    return {"success": True, "data": get_telegram_channel().status()}


@router.post("/telegram")
async def telegram_action(body: TelegramRequest):
    from packages.channels.telegram_channel import (
        get_telegram_channel,
        issue_pairing_code,
        write_config,
    )

    if body.action == "pairing_code":
        return {"success": True, "data": {"pairing_code": issue_pairing_code()}}
    if body.bot_token:
        write_config(bot_token=body.bot_token.strip())
    started = get_telegram_channel().start()
    return {"success": True, "data": started}


# ── E-Stop sentinel (F2-9) ───────────────────────────────────────────


class EStopRequest(BaseModel):
    action: str = Field(..., pattern=r"^(on|off)$")
    reason: str | None = Field(None, max_length=200)


@router.get("/estop")
async def estop_status_endpoint():
    from packages.kernel.watchdog_tools import estop_status

    return {"success": True, "data": estop_status()}


@router.post("/estop")
async def estop_action(body: EStopRequest):
    from packages.kernel.watchdog_tools import set_estop

    return {"success": True, "data": set_estop(body.action == "on", body.reason or "")}


# ── Task templates (F3-6: rollout → one-click re-run) ────────────────


class TemplateRequest(BaseModel):
    task_id: str = Field(..., min_length=8, max_length=64)
    name: str = Field(..., min_length=1, max_length=60)


@router.get("/templates")
async def templates_list():
    from packages.kernel.task_templates import list_templates

    return {"success": True, "data": list_templates()}


@router.post("/templates")
async def templates_create(body: TemplateRequest):
    from packages.kernel.task_templates import save_from_rollout

    tpl = save_from_rollout(body.task_id, body.name)
    if tpl is None:
        raise HTTPException(status_code=404, detail="Rollout not found or no completed steps")
    return {"success": True, "data": tpl}


@router.delete("/templates/{name}")
async def templates_delete(name: str):
    from packages.kernel.task_templates import delete_template

    if not delete_template(name):
        raise HTTPException(status_code=404, detail="Template not found")
    return {"success": True, "data": {"deleted": name}}


# ── MoA (F2-8) ────────────────────────────────────────────────────────


class MoARequest(BaseModel):
    prompt: str = Field(..., min_length=5, max_length=5000)
    providers: list[str] | None = Field(None, max_length=4)


@router.post("/moa", dependencies=[Depends(require_admin())])
async def moa_endpoint(body: MoARequest):
    """F2-8: 2-3 models answer in parallel, synthesizer merges. Opt-in."""
    from packages.kernel.review_engine import moa_generate

    result = await moa_generate(body.prompt, body.providers)
    return {"success": True, "data": result}


# ── Background review (F2-10) ─────────────────────────────────────────


@router.get("/review/{task_id}")
async def review_endpoint(task_id: str):
    """F2-10: on-demand rollout review (same engine the executor fires)."""
    from packages.kernel.review_engine import review_rollout

    report = await review_rollout(task_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Rollout too short to review")
    return {"success": True, "data": report}


# ── Write protection (F1-9 slice) ────────────────────────────────────


class ProtectRequest(BaseModel):
    path: str = Field(..., max_length=500)
    protect: bool = True


@router.post("/write-protect", dependencies=[Depends(require_admin())])
async def write_protect(body: ProtectRequest):
    """F1-9 slice: toggle read-only on a directory tree (attrib /S /D)."""
    from packages.kernel.review_engine import protect_directory

    ok = protect_directory(body.path, body.protect)
    if not ok:
        raise HTTPException(status_code=400, detail="Failed to toggle protection")
    return {"success": True, "data": {"path": body.path, "protected": body.protect}}


# ── N2: skill lifecycle (extract→approve→demote) ─────────────────────


class SkillLifecycleRequest(BaseModel):
    candidate_id: str = Field(..., min_length=3, max_length=64)
    action: str = Field(..., pattern=r"^(approve|reject)$")


@router.get("/skill-lifecycle", dependencies=[Depends(require_admin())])
async def skill_lifecycle_list():
    """N2: candidates / stable / demoted skills."""
    from packages.kernel.skill_lifecycle import list_lifecycle

    return {"success": True, "data": list_lifecycle()}


@router.post("/skill-lifecycle", dependencies=[Depends(require_admin())])
async def skill_lifecycle_action(body: SkillLifecycleRequest):
    from packages.kernel.skill_lifecycle import approve_candidate, _load_meta

    if body.action == "approve":
        result = approve_candidate(body.candidate_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Candidate not found")
        return {"success": True, "data": result}
    # reject: remove from candidates
    meta = _load_meta()
    before = len(meta.get("candidates", []))
    meta["candidates"] = [c for c in meta.get("candidates", []) if c["id"] != body.candidate_id]
    from packages.kernel.skill_lifecycle import _save_meta

    _save_meta(meta)
    return {"success": True, "data": {"rejected": before > len(meta["candidates"])}}


# ── N3: LLM cost tracker ─────────────────────────────────────────────


@router.get("/cost", dependencies=[Depends(require_admin())])
async def cost_summary():
    """N3: today's spend, per-provider breakdown, recent anomalies."""
    from packages.kernel.cost_tracker import get_credential_pool_status, get_summary

    return {"success": True, "data": {**get_summary(), **get_credential_pool_status()}}


# ── P9 (batch 21): usage dashboard data ─────────────────────────────


@router.get("/usage", dependencies=[Depends(require_admin())])
async def usage_dashboard(range: str = "7d"):
    """P9: four-segment usage + daily series for the console dashboard."""
    from packages.kernel.cost_tracker import get_usage

    days = {"today": 1, "7d": 7, "30d": 30}.get(range, 7)
    return {"success": True, "data": get_usage(days=days)}


# ── P7 (batch 21): SQLite backup/restore ────────────────────────────


def _backup_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    d = Path(data) / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _db_url() -> str:
    import os

    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("sqlite"):
        return url
    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return "sqlite:///" + str(Path(data) / "agent_platform.db")


@router.get("/backup", dependencies=[Depends(require_admin())])
async def backup_list():
    """P7: list available database backups."""
    from packages.admin.backup_service import BackupService

    return {"success": True, "data": {"backups": BackupService.list_backups(str(_backup_dir()))}}


@router.post("/backup", dependencies=[Depends(require_admin())])
async def backup_create():
    """P7: create a timestamped, integrity-checked SQLite backup (online-safe)."""
    from packages.admin.backup_service import BackupError, BackupService

    try:
        path = BackupService.create_backup(_db_url(), str(_backup_dir()))
    except BackupError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"success": True, "data": {"created": Path(path).name}}


class BackupRestoreRequest(BaseModel):
    file: str = Field(..., min_length=1, max_length=120)  # filename only, no paths


@router.post("/backup/restore", dependencies=[Depends(require_admin())])
async def backup_restore(body: BackupRestoreRequest):
    """P7: restore the DB from a backup (filename must be one from /backup).

    A safety backup of the current DB is taken first. On Windows the live DB
    file may be locked by open connections — in that case restore fails with
    a restart hint instead of corrupting anything.
    """
    from packages.admin.backup_service import BackupError, BackupService, RestoreError

    name = Path(body.file.replace("\\", "/")).name  # strip any path components
    backup_dir = _backup_dir()
    source = (backup_dir / name).resolve()
    if backup_dir.resolve() not in source.parents:
        raise HTTPException(status_code=400, detail="backup file not in backup dir")
    if not source.exists():
        raise HTTPException(status_code=404, detail=f"backup '{name}' not found")
    try:
        BackupService.create_backup(_db_url(), str(backup_dir))  # safety snapshot
        BackupService.restore_backup(_db_url(), str(source), str(backup_dir))
    except RestoreError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (BackupError, PermissionError) as e:
        raise HTTPException(
            status_code=409,
            detail=f"restore failed (DB 可能被服务占用，请重启服务后再试): {e}",
        )
    return {"success": True, "data": {"restored": name, "hint": "建议重启服务使恢复生效"}}


@router.delete("/backup/{name}", dependencies=[Depends(require_admin())])
async def backup_delete(name: str):
    """P7: delete a backup file."""
    from packages.admin.backup_service import BackupError, BackupService

    target = (_backup_dir() / Path(name.replace("\\", "/")).name).resolve()
    try:
        if not BackupService.delete_backup(str(target), str(_backup_dir())):
            raise HTTPException(status_code=404, detail=f"backup '{name}' not found")
    except BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": {"deleted": Path(name).name}}


# ── N4: Web terminal ─────────────────────────────────────────────────


class TerminalRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)
    timeout: int = Field(30, ge=5, le=120)


@router.post("/terminal", dependencies=[Depends(require_admin())])
async def web_terminal(body: TerminalRequest):
    """N4: run a shell command and return output (for the web terminal panel)."""
    import time as _time

    from packages.kernel.terminal_bus_dag import run_terminal_command

    t0 = _time.time()
    result = await run_terminal_command(body.command, body.timeout)
    result["duration_s"] = round(_time.time() - t0, 2)
    return {"success": True, "data": result}


# ── N5: Consensus bus ────────────────────────────────────────────────


class ConsensusRequest(BaseModel):
    action: str = Field(..., pattern=r"^(propose|vote|resolve|list)$")
    proposal_id: str | None = Field(None, max_length=64)
    content: str | None = Field(None, max_length=500)
    voter: str | None = Field(None, max_length=50)
    choice: str | None = Field(None, pattern=r"^(yes|no|abstain)$")


@router.get("/consensus", dependencies=[Depends(require_admin())])
async def consensus_list():
    from packages.kernel.terminal_bus_dag import list_proposals

    return {"success": True, "data": list_proposals()}


@router.post("/consensus", dependencies=[Depends(require_admin())])
async def consensus_action(body: ConsensusRequest):
    from packages.kernel.terminal_bus_dag import list_proposals, propose, resolve, vote

    if body.action == "propose":
        if not body.proposal_id or not body.content:
            raise HTTPException(status_code=400, detail="proposal_id and content required")
        return {"success": True, "data": propose(body.proposal_id, body.content, body.voter or "user")}
    if body.action == "vote":
        if not body.proposal_id or not body.voter or not body.choice:
            raise HTTPException(status_code=400, detail="proposal_id, voter, choice required")
        ok = vote(body.proposal_id, body.voter, body.choice)
        if not ok:
            raise HTTPException(status_code=400, detail="vote rejected (not open or invalid)")
        return {"success": True, "data": {"voted": True}}
    if body.action == "resolve":
        if not body.proposal_id:
            raise HTTPException(status_code=400, detail="proposal_id required")
        return {"success": True, "data": resolve(body.proposal_id)}
    return {"success": True, "data": list_proposals()}


# ── N6: Task DAG ─────────────────────────────────────────────────────


class DAGRequest(BaseModel):
    action: str = Field(..., pattern=r"^(add|sort|cycle|ready|graph)$")
    task_id: str | None = Field(None, max_length=64)
    depends_on: list[str] | None = Field(None, max_length=20)
    completed: list[str] | None = Field(None, max_length=100)


# module-level DAG instance (persists for the server lifetime)
_dag_instance = None


def _get_dag():
    global _dag_instance
    if _dag_instance is None:
        from packages.kernel.terminal_bus_dag import TaskDAG

        _dag_instance = TaskDAG()
    return _dag_instance


@router.post("/dag", dependencies=[Depends(require_admin())])
async def dag_action(body: DAGRequest):
    dag = _get_dag()
    if body.action == "add":
        if not body.task_id:
            raise HTTPException(status_code=400, detail="task_id required")
        dag.add_task(body.task_id, body.depends_on)
        cycle = dag.detect_cycle()
        if cycle:
            dag.remove_task(body.task_id)
            raise HTTPException(status_code=409, detail=f"cycle detected: {' → '.join(cycle)}")
        return {"success": True, "data": {"added": body.task_id, "valid_dag": True}}
    if body.action == "sort":
        order = dag.topo_sort()
        if order is None:
            raise HTTPException(status_code=409, detail="cycle detected — cannot sort")
        return {"success": True, "data": {"order": order}}
    if body.action == "cycle":
        cycle = dag.detect_cycle()
        return {"success": True, "data": {"has_cycle": cycle is not None, "cycle": cycle}}
    if body.action == "ready":
        return {"success": True, "data": {"ready": dag.get_ready(set(body.completed or []))}}
    return {"success": True, "data": dag.to_dict()}

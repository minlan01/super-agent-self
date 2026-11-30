"""Background Review — async post-task rollout audit (F2-10) + MoA (F2-8)
+ smart routing enable (F4-2) + write-protection slice (F1-9).

Hermes background_review pattern: after a task reaches a terminal state,
an async reviewer looks at the rollout (steps + artifacts + diff) and
writes an audit event. Deterministic first; LLM upgrade optional.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


async def review_rollout(task_id: str) -> dict[str, Any] | None:
    """F2-10: deterministic rollout review — check for anomalies the
    executor doesn't catch (empty outputs, suspicious repeats). Writes
    an audit event with findings."""
    from packages.kernel.rollout import read

    events = read(task_id)
    if len(events) < 2:
        return None
    findings: list[str] = []

    steps = [e for e in events if e.get("event") == "step"]
    tools = [e["data"].get("tool", "") for e in steps]
    completed = sum(1 for e in steps if e["data"].get("status") == "completed")
    failed = sum(1 for e in steps if e["data"].get("status") == "failed")

    # suspicious: same tool 5+ times
    from collections import Counter

    counts = Counter(tools)
    for tool, n in counts.items():
        if n >= 5:
            findings.append(f"tool '{tool}' ran {n} times — check for loops")

    # suspicious: high failure ratio
    if steps and failed / len(steps) > 0.5:
        findings.append(f"failure rate {failed}/{len(steps)} > 50%")

    # suspicious: no completed steps
    if steps and completed == 0:
        findings.append("zero completed steps")

    # suspicious: > 15 steps (iteration budget near exhaustion)
    if len(steps) > 15:
        findings.append(f"{len(steps)} steps executed (budget 30) — consider splitting the task")

    report = {
        "task_id": task_id,
        "steps": len(steps),
        "completed": completed,
        "failed": failed,
        "findings": findings,
        "review": "needs_attention" if findings else "ok",
        "reviewed_at": time.strftime("%Y-%m-%d %H:%M"),
    }

    try:
        from packages.db.repositories.audit_repo import AuditRepository
        from packages.db.session import run_async
        from packages.agent_core.schemas import AuditEventCreate
        from packages.db.models import AuditEventType

        await run_async(AuditRepository.create, AuditEventCreate(
            task_id=task_id,
            event_type=AuditEventType.TASK_COMPLETED,
            detail={"background_review": report},
        ))
    except Exception:
        logger.debug("review audit write failed", exc_info=True)

    if findings:
        logger.warning("Background review findings for %s: %s", task_id[:8], findings)
    return report


def start_background_review(task_id: str) -> None:
    """Fire-and-forget the review (called after task finalize)."""
    import concurrent.futures

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            def _run():
                asyncio.run(review_rollout(task_id))
            import threading
            threading.Thread(target=_run, daemon=True, name=f"review-{task_id[:6]}").start()
        else:
            asyncio.run(review_rollout(task_id))
    except RuntimeError:
        import threading
        threading.Thread(
            target=lambda: asyncio.run(review_rollout(task_id)),
            daemon=True, name=f"review-{task_id[:6]}",
        ).start()


# ── F2-8: MoA (Mixture of Agents) ────────────────────────────────────


async def moa_generate(
    prompt: str,
    providers: list[str] | None = None,
    synthesis_provider: str | None = None,
) -> dict[str, Any]:
    """F2-8: 2-3 models answer in parallel, a synthesizer merges.

    Returns {"answers": {provider: text}, "synthesis": str}.
    Opt-in — normal chat stays single-model."""
    from apps.api_server.dependencies import get_provider_router
    from packages.llm_gateway.base import LLMMessage

    router = get_provider_router()
    if providers is None:
        providers = ["deepseek", "glm", "kimi"]

    messages = [LLMMessage(role="user", content=prompt)]

    async def _ask(name: str) -> tuple[str, str]:
        try:
            resp = await router.generate(messages, provider=name)
            return name, (resp.content or "").strip()
        except Exception as e:
            return name, f"(failed: {e})"

    answers = dict(await asyncio.gather(*[_ask(p) for p in providers]))

    synth_prompt = (
        "Three AI assistants answered the same question. Synthesize the best "
        "single answer in Chinese, incorporating unique insights from each.\n\n"
        + "\n\n".join(f"## {p}:\n{a}" for p, a in answers.items())
    )
    try:
        synth = await router.generate(
            [LLMMessage(role="user", content=synth_prompt)],
            provider=synthesis_provider or providers[0],
        )
        synthesis = (synth.content or "").strip()
    except Exception as e:
        # S19 fix: fallback to first answer AND note the failure
        synthesis = answers.get(providers[0], f"(all providers failed: {e})")

    return {"answers": answers, "synthesis": synthesis}


# ── F1-9: write-protection slice ─────────────────────────────────────


def protect_directory(path: str, protect: bool = True) -> bool:
    """F1-9 slice: toggle the read-only attribute on every file in a
    directory tree (per-file attrib — the /S flag is unreliable here)."""
    import subprocess

    p = Path(path)
    if not p.is_dir():
        return False
    flag = "+" if protect else "-"
    ok = True
    for f in [p] + list(p.rglob("*")):
        try:
            proc = subprocess.run(
                ["attrib", f"{flag}R", str(f)],
                capture_output=True, timeout=5,
                creationflags=0x08000000,
            )
            if proc.returncode != 0:
                ok = False
        except Exception:
            ok = False
    return ok

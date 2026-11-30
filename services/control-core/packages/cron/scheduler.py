"""Cron Scheduler — background thread for scheduled task execution."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from packages.cron.jobs import JobStore

logger = logging.getLogger(__name__)


class CronScheduler:
    """Background thread that checks for due jobs every 60 seconds and executes them."""

    def __init__(
        self,
        job_store: JobStore,
        executor_fn: Callable[[str, str], Any] | None = None,
        tick_interval: int = 60,
    ):
        self.job_store = job_store
        self.executor_fn = executor_fn
        self.tick_interval = tick_interval
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._job_errors: dict[str, list[str]] = {}
        self._max_tracked_jobs = 100
        self._errors_lock = threading.Lock()
        self._watch_states: dict[str, bool] = {}  # on-exit: job_id -> process seen

    def _cleanup_stale_errors(self) -> None:
        """Remove error records for jobs that no longer exist."""
        if not hasattr(self.job_store, 'list_jobs'):
            return
        jobs = self.job_store.list_jobs()
        known_ids = {j.id if hasattr(j, 'id') else str(j) for j in jobs}
        if not known_ids:
            return
        with self._errors_lock:
            stale = [jid for jid in self._job_errors if jid not in known_ids]
            for jid in stale:
                del self._job_errors[jid]
            if len(self._job_errors) > self._max_tracked_jobs:
                sorted_ids = sorted(self._job_errors, key=lambda k: len(self._job_errors[k]), reverse=True)
                for jid in sorted_ids[self._max_tracked_jobs:]:
                    del self._job_errors[jid]

    def start(self) -> None:
        """Start the scheduler background thread."""
        if self._thread is not None and self._thread.is_alive():
            logger.warning("Scheduler already running")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="cron-scheduler")
        self._thread.start()
        logger.info("Cron scheduler started (interval: %ds)", self.tick_interval)

    def stop(self) -> None:
        """Stop the scheduler."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        logger.info("Cron scheduler stopped")

    def _run(self) -> None:
        """Main loop — tick at interval."""
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as e:
                logger.warning("Cron job error: %s", e)
            self._stop_event.wait(self.tick_interval)

    def tick(self) -> list[dict[str, Any]]:
        """Check for due jobs and execute them. Returns list of execution results."""
        self._cleanup_stale_errors()
        now = datetime.now(UTC)
        due_jobs = self.job_store.get_due_jobs(now)

        # on-exit / on-stream watchers (B4+F1-2): stateful transitions checked
        # here instead of is_due.
        for job in list(self.job_store.list_jobs() if hasattr(self.job_store, "list_jobs") else []):
            parsed = getattr(job, "_parsed", None) or {}
            if not job.enabled:
                continue
            if parsed.get("type") == "on_exit":
                if self._process_disappeared(job.id, parsed["process"]):
                    logger.info("on-exit fired for job '%s' (process %s gone)", job.name, parsed["process"])
                    self._execute_job(job)
                    self.job_store.update_job(job.id, last_run_at=now)
                    self.job_store.mark_oneshot_executed(job.id)
            elif parsed.get("type") == "on_stream":
                self._ensure_stream_watcher(job, parsed)

        # Topological sort: dependencies run before dependents
        due_jobs = self._topo_sort(due_jobs)

        results = []
        for job in due_jobs:
            logger.info("Executing cron job '%s' (%s)", job.name, job.id)
            result = self._execute_job(job)
            results.append(result)

            # Update last_run_at
            self.job_store.update_job(job.id, last_run_at=now)

            # Mark one-shot jobs as executed to prevent re-run
            parsed = getattr(job, "_parsed", None)
            if parsed and parsed.get("type") == "oneshot" and hasattr(self.job_store, "mark_oneshot_executed"):
                self.job_store.mark_oneshot_executed(job.id)

        return results

    def _process_disappeared(self, job_id: str, image_name: str) -> bool:
        """True when the process was seen running once and is now gone."""
        running = self._is_process_running(image_name)
        was = self._watch_states.get(job_id, False)
        self._watch_states[job_id] = running
        return was and not running

    def _ensure_stream_watcher(self, job: Any, parsed: dict[str, Any]) -> None:
        """F1-2: spawn (once) a reader thread for the job's command; fire the
        job when an output line matches the pattern.

        S8 note: shell=False with an argv list blocks direct shell metachar
        injection. However, argv[0] may be 'cmd' or 'powershell' — when it
        is, subsequent args get reassembled by the shell interpreter, so
        && and | DO work through this path. The schedule string comes from
        the jobs API (user/agent configured), same trust level as cron
        'command' payloads. Risk documented here; full sandboxing of
        on-stream commands is a future item."""
        watchers = getattr(self, "_stream_threads", None)
        if watchers is None:
            watchers = self._stream_threads = {}
        if job.id in watchers:
            return
        import shlex
        import subprocess
        import threading as _th

        command: str = str(parsed.get("command") or "")
        if not command or len(command) > 500:
            logger.warning("on-stream rejected suspicious command for '%s'", job.name)
            return
        try:
            argv = [a.strip('"') for a in shlex.split(command, posix=False)]
        except ValueError:
            logger.warning("on-stream command parse failed for '%s'", job.name)
            return

        try:
            proc = subprocess.Popen(
                argv, shell=False,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
        except Exception as exc:
            logger.warning("on-stream spawn failed for '%s': %s", job.name, exc)
            return

        pattern = re.compile(str(parsed.get("pattern") or ""))
        watchers[job.id] = proc

        def reader(job_id: str, job_name: str, store: Any) -> None:
            try:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace")
                    if pattern.search(line):
                        logger.info("on-stream fired for job '%s' (line: %s)", job_name, line[:80])
                        try:
                            fresh = store.get_job(job_id)
                            if fresh is not None and fresh.enabled:
                                self._execute_job(fresh)
                                store.update_job(job_id, last_run_at=datetime.now(UTC))
                                store.mark_oneshot_executed(job_id)
                        except Exception:
                            logger.debug("on-stream execute failed", exc_info=True)
                        break  # fire once, stop reading
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
                watchers.pop(job_id, None)

        _th.Thread(target=reader, args=(job.id, job.name, self.job_store),
                   daemon=True, name=f"on-stream-{job.id[:6]}").start()

    @staticmethod
    def _is_process_running(image_name: str) -> bool:
        import subprocess

        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
                capture_output=True, timeout=10,
                creationflags=0x08000000,
            )
            return image_name.lower() in proc.stdout.decode("gbk", errors="replace").lower()
        except Exception:
            return False

    def _topo_sort(self, jobs: list[Any]) -> list[Any]:
        """Sort jobs so that dependencies (context_from) run before dependents."""
        if not jobs:
            return jobs

        job_map = {job.id: job for job in jobs}
        job_ids = set(job_map.keys())

        # Build in-degree and adjacency for jobs in this batch only
        in_degree: dict[str, int] = {jid: 0 for jid in job_ids}
        # adj[a] = [b] means a must run before b
        adj: dict[str, list[str]] = {jid: [] for jid in job_ids}

        for job in jobs:
            for upstream_id in job.context_from:
                if upstream_id in job_ids:
                    adj[upstream_id].append(job.id)
                    in_degree[job.id] += 1

        # Kahn's algorithm
        queue = deque(jid for jid, deg in in_degree.items() if deg == 0)
        sorted_ids: list[str] = []

        while queue:
            jid = queue.popleft()
            sorted_ids.append(jid)
            for neighbor in adj[jid]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        # If cycle among due jobs, fall back to original order
        if len(sorted_ids) != len(job_ids):
            return jobs

        return [job_map[jid] for jid in sorted_ids]

    def _execute_job(self, job: Any) -> dict[str, Any]:
        """Execute a single cron job."""
        if self.executor_fn is None:
            logger.warning("No executor function configured, skipping job '%s'", job.name)
            return {"job_id": job.id, "status": "skipped", "reason": "no executor"}

        # Build goal with context_from upstream outputs
        goal = job.goal
        if job.context_from:
            context_parts = []
            for upstream_id in job.context_from:
                upstream = self.job_store.get_job(upstream_id)
                if upstream and upstream.last_output:
                    context_parts.append(f"[Output from '{upstream.name}']:\n{upstream.last_output}")
            if context_parts:
                goal = "\n\n".join(context_parts) + "\n\n---\n\n" + goal

        try:
            result = self.executor_fn(goal, job.edition)
            if asyncio.iscoroutine(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None and loop.is_running():
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        result = pool.submit(asyncio.run, result).result(timeout=300)
                else:
                    result = asyncio.run(result)
            logger.info("Cron job '%s' completed: %s", job.name, str(result)[:200])
            self.job_store.update_job(
                job.id, last_output=str(result), consecutive_failures=0,
            )
            # B6: success delivery is opt-in per job
            if getattr(job, "notify_on_success", False):
                self._deliver(
                    job, success=True,
                    message=f"定时任务「{job.name}」完成：{str(result)[:200]}",
                )
            return {"job_id": job.id, "status": "completed", "result": str(result)}
        except Exception as exc:
            logger.exception("Cron job '%s' failed", job.name)
            with self._errors_lock:
                errors = self._job_errors.setdefault(job.id, [])
                errors.append(f"{datetime.now(UTC).isoformat()}: {type(exc).__name__}")
                if len(errors) > 50:
                    self._job_errors[job.id] = errors[-50:]

            # B4 failure self-governance (OpenClaw pattern): count, back off
            # nothing (interval already spaces runs), auto-disable + alert.
            failures = getattr(job, "consecutive_failures", 0) + 1
            threshold = getattr(job, "auto_disable_threshold", 3) or 3
            updates: dict[str, Any] = {"consecutive_failures": failures}
            auto_disabled = False
            if failures >= threshold:
                updates.update(enabled=False, auto_disabled=True)
                auto_disabled = True
            self.job_store.update_job(job.id, **updates)

            # B6: failures always alert (delivery split from success route)
            note = (
                f"已连续失败 {threshold} 次，任务已自动停用，请检查后手动重新启用"
                if auto_disabled
                else f"第 {failures} 次失败（{threshold} 次后将自动停用）"
            )
            self._deliver(
                job, success=False,
                message=f"定时任务「{job.name}」失败（{type(exc).__name__}）：{note}",
            )
            # surface on the kernel bus too (failover/degradation visibility)
            try:
                from packages.kernel.event_bus import emit_warning, get_event_bus

                emit_warning(
                    get_event_bus(), "cron",
                    f"cron job '{job.name}' failed ({failures}/{threshold})",
                    job_id=job.id, auto_disabled=auto_disabled,
                )
            except Exception:
                pass
            return {
                "job_id": job.id,
                "status": "failed",
                "error": type(exc).__name__,
                "consecutive_failures": failures,
                "auto_disabled": auto_disabled,
            }

    def _deliver(self, job: Any, *, success: bool, message: str) -> None:
        """Best-effort notification delivery (system notification + WS)."""
        try:
            from packages.notification.notification_service import notification_service
            from packages.notification.ws_broadcaster import notification_broadcaster

            notification = notification_service.create(
                user_id="default",
                ntype="info" if success else "warning",
                title="SuperSelf 定时任务",
                message=message,
            )
            import asyncio as _aio

            try:
                loop = _aio.get_event_loop()
                if loop.is_running():
                    return  # broadcaster is async; the create() above persists it
                _aio.run(notification_broadcaster.broadcast_notification("default", notification))
            except Exception:
                pass
        except Exception:
            logger.debug("cron delivery failed (non-critical)", exc_info=True)

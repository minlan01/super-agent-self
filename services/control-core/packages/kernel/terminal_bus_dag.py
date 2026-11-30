"""Web Terminal (N4) + Consensus Bus (N5) + Task DAG (N6).

N4: simple web terminal — POST /system/terminal runs a command, streams
     output via SSE (kernel event bus). Frontend renders a terminal panel.
N5: consensus voting bus — agents/models propose, vote, majority decides.
     Complements MoA (parallel answers) with structured decision-making.
N6: task DAG — declare dependencies between tasks, topological sort for
     execution order, cycle detection rejects impossible graphs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Any

logger = logging.getLogger(__name__)

# ── N4: Web Terminal ─────────────────────────────────────────────────


async def run_terminal_command(command: str, timeout: int = 30) -> dict[str, Any]:
    """N4: execute a shell command and stream output to the kernel bus.

    P1 (batch 19): same command_safety gate as shell.execute — the web
    terminal must not be a bypass route for dangerous/injection patterns.
    """
    import subprocess

    from packages.policy.command_safety import CommandSafetyChecker

    safe, reason = CommandSafetyChecker().check_all(command)
    if not safe:
        return {
            "exit_code": -2,
            "output": f"command blocked by safety checker: {reason}",
            "command": command[:200],
        }

    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        output = out.decode("utf-8", errors="replace")[-4000:]
        return {
            "exit_code": proc.returncode,
            "output": output,
            "command": command[:200],
            "duration_s": 0,  # filled by caller
        }
    except asyncio.TimeoutError:
        proc.kill()
        return {"exit_code": -1, "output": f"(timeout after {timeout}s)", "command": command[:200]}
    except Exception as e:
        return {"exit_code": -1, "output": f"error: {e}", "command": command[:200]}


# ── N5: Consensus Voting Bus ─────────────────────────────────────────

_proposals: dict[str, dict[str, Any]] = {}
_votes: dict[str, dict[str, str]] = defaultdict(dict)  # proposal_id -> {voter: vote}


def propose(proposal_id: str, content: str, proposer: str = "system") -> dict[str, Any]:
    """N5: an agent proposes something; others vote."""
    _proposals[proposal_id] = {
        "id": proposal_id,
        "content": content[:500],
        "proposer": proposer,
        "created_at": time.strftime("%H:%M:%S"),
        "status": "open",
    }
    _votes[proposal_id] = {}
    return _proposals[proposal_id]


def vote(proposal_id: str, voter: str, choice: str) -> bool:
    """Cast a vote (yes/no/abstain)."""
    if proposal_id not in _proposals:
        return False
    if _proposals[proposal_id]["status"] != "open":
        return False
    if choice not in ("yes", "no", "abstain"):
        return False
    _votes[proposal_id][voter] = choice
    return True


def resolve(proposal_id: str, min_voters: int = 2) -> dict[str, Any]:
    """Resolve by majority; ties count as rejected."""
    if proposal_id not in _proposals:
        return {"error": "not found"}
    votes = _votes.get(proposal_id, {})
    if len(votes) < min_voters:
        return {"status": "pending", "votes": len(votes), "need": min_voters}
    yes = sum(1 for v in votes.values() if v == "yes")
    no = sum(1 for v in votes.values() if v == "no")
    decision = "accepted" if yes > no else "rejected" if no > yes else "tie_rejected"
    _proposals[proposal_id]["status"] = decision
    return {
        "status": decision,
        "yes": yes, "no": no, "abstain": len(votes) - yes - no,
        "total_voters": len(votes),
    }


def list_proposals() -> list[dict[str, Any]]:
    return list(_proposals.values())[-20:]


# ── N6: Task DAG + Cycle Detection ───────────────────────────────────


class TaskDAG:
    """Directed acyclic graph for task dependencies."""

    def __init__(self) -> None:
        self._edges: dict[str, list[str]] = defaultdict(list)  # task -> [depends_on]
        self._nodes: set[str] = set()

    def add_task(self, task_id: str, depends_on: list[str] | None = None) -> None:
        self._nodes.add(task_id)
        for dep in depends_on or []:
            self._edges[task_id].append(dep)
            self._nodes.add(dep)

    def remove_task(self, task_id: str) -> None:
        self._nodes.discard(task_id)
        self._edges.pop(task_id, None)
        for deps in self._edges.values():
            if task_id in deps:
                deps.remove(task_id)

    def detect_cycle(self) -> list[str] | None:
        """Return the cycle path if found, None if DAG is valid."""
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {n: WHITE for n in self._nodes}
        path: list[str] = []

        def dfs(node: str) -> list[str] | None:
            color[node] = GRAY
            path.append(node)
            for dep in self._edges.get(node, []):
                if color[dep] == GRAY:
                    # found cycle — extract from path
                    idx = path.index(dep)
                    return path[idx:] + [dep]
                if color[dep] == WHITE:
                    result = dfs(dep)
                    if result:
                        return result
            path.pop()
            color[node] = BLACK
            return None

        for node in self._nodes:
            if color[node] == WHITE:
                result = dfs(node)
                if result:
                    return result
        return None

    def topo_sort(self) -> list[str] | None:
        """Kahn's algorithm — None if cycle exists."""
        cycle = self.detect_cycle()
        if cycle:
            return None
        in_degree = {n: 0 for n in self._nodes}
        for task, deps in self._edges.items():
            for dep in deps:
                in_degree[task] += 1

        queue = deque(sorted(n for n, d in in_degree.items() if d == 0))
        result: list[str] = []
        while queue:
            node = queue.popleft()
            result.append(node)
            for task, deps in self._edges.items():
                if node in deps:
                    in_degree[task] -= 1
                    if in_degree[task] == 0:
                        queue.append(task)

        return result if len(result) == len(self._nodes) else None

    def get_ready(self, completed: set[str]) -> list[str]:
        """Tasks whose dependencies are all satisfied."""
        ready = []
        for task in self._nodes:
            if task in completed:
                continue
            deps = self._edges.get(task, [])
            if all(d in completed for d in deps):
                ready.append(task)
        return sorted(ready)

    def to_dict(self) -> dict[str, list[str]]:
        return {k: v for k, v in self._edges.items() if v}

"""Document Index + search tool (F3-3) — local-doc RAG, text-first.

Indexes a directory (md/txt/csv/json/code — anything textual) into
SQLite FTS5 trigram chunks, then `doc.search` answers "我文档里关于 X
怎么说的" with file + chunk citations.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

logger = logging.getLogger(__name__)

_TEXT_SUFFIXES = {
    ".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".toml", ".ini",
    ".py", ".js", ".ts", ".html", ".css", ".sql", ".sh", ".ps1", ".log",
}
_PRUNE_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".cache"}
_CHUNK_CHARS = 600
_MAX_FILE_BYTES = 2 * 1024 * 1024


def _db_path() -> Path:
    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "doc_index.db"


# FILE_ATTRIBUTE_REPARSE_POINT — set on symlinks AND directory junctions /
# mount points. Junctions are invisible to Path.is_symlink() but os.walk /
# rglob happily descend into them, so the reparse attribute is the only
# reliable Windows-side link detector.
_REPARSE_POINT = 0x400


def _is_reparse(p: Path) -> bool:
    """True for symlinks, Windows junctions and other reparse points."""
    try:
        st = p.stat(follow_symlinks=False)
    except OSError:
        return p.is_symlink()
    return p.is_symlink() or bool(
        getattr(st, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _link_status(p: Path, root_allowed: Path) -> str:
    """Classify a reparse point: 'outside' | 'self' | 'inside'.

    'outside' = resolves outside the allowed root (security violation);
    'self'    = resolves to itself (cloud placeholder etc., not a link);
    'inside'  = links elsewhere inside the root (content reachable via real path).
    """
    try:
        resolved = p.resolve()
    except OSError:
        return "outside"
    if resolved != root_allowed and root_allowed not in resolved.parents:
        return "outside"
    return "self" if resolved == p else "inside"


def _walk_guarded(root: Path, root_allowed: Path) -> tuple[list[Path], list[str]]:
    """Single-pass traversal (R1+P1): (candidate files, link violations).

    One os.walk replaces the old two full rglob passes (symlink precheck +
    indexing). Junction/symlink directories are pruned from dirnames BEFORE
    descent — os.walk follows junctions even with followlinks=False on
    Windows, so mutating dirnames[:] is the only way to not walk through them.
    """
    files: list[Path] = []
    violations: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        keep: list[str] = []
        for d in dirnames:
            p = Path(dirpath) / d
            if d in _PRUNE_DIRS:
                continue
            if _is_reparse(p):
                status = _link_status(p, root_allowed)
                if status == "outside":
                    violations.append(str(p))
                    continue
                if status == "self":
                    keep.append(d)  # cloud placeholder: plain directory
                # 'inside': skip — real path indexes the content once
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            p = Path(dirpath) / f
            if _is_reparse(p):
                status = _link_status(p, root_allowed)
                if status == "outside":
                    violations.append(str(p))
                # 'inside': skip (dup of real path); 'self': index normally
                if status != "self":
                    continue
            files.append(p)
    return files, violations


@contextlib.contextmanager
def _connect():
    """Open, yield, commit, and REALLY close (sqlite `with` only commits)."""
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS docs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL,
            chunk TEXT NOT NULL,
            position INTEGER DEFAULT 0,
            indexed_at REAL NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(chunk, tokenize='trigram');
        """
    )
    conn.commit()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def index_directory(
    root: str, root_allowed: str | Path | None = None
) -> dict[str, Any]:
    """Guarded single-pass index (R1+P1).

    Traverses once, detecting junction/symlink escapes as it goes; on any
    violation it aborts BEFORE the DB is touched (previous index preserved).
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return {"error": f"not a directory: {root}"}
    allowed_root = Path(root_allowed).resolve() if root_allowed else root_path

    files, violations = _walk_guarded(root_path, allowed_root)
    if violations:
        return {
            "error": (
                "junction/symlink detected pointing outside allowed area: "
                f"{violations[0]} ({len(violations)} total)"
            ),
            "symlink_leaks": violations,
        }

    indexed = chunks = 0
    t0 = time.time()
    with _connect() as conn:
        conn.execute("DELETE FROM docs")
        conn.execute("DELETE FROM docs_fts")
        for p in files:
            try:
                if (
                    p.suffix.lower() not in _TEXT_SUFFIXES
                    or p.stat().st_size > _MAX_FILE_BYTES
                ):
                    continue
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            indexed += 1
            for i in range(0, len(text), _CHUNK_CHARS):
                chunk = text[i : i + _CHUNK_CHARS].strip()
                if not chunk:
                    continue
                conn.execute(
                    "INSERT INTO docs (path, chunk, position, indexed_at) VALUES (?,?,?,?)",
                    (str(p), chunk, i, t0),
                )
                conn.execute(
                    "INSERT INTO docs_fts (rowid, chunk) VALUES (last_insert_rowid(), ?)",
                    (chunk,),
                )
                chunks += 1
    return {
        "root": str(root_path), "files": indexed, "chunks": chunks,
        "seconds": round(time.time() - t0, 1),
    }


def _fts_query(query: str) -> str:
    cleaned = re.sub(r'[^\u4e00-\u9fffA-Za-z0-9 ]', " ", query)
    parts = [f'"{p}"' for p in cleaned.split() if p] or ['"*"']
    return " OR ".join(parts)


def search_docs(query: str, limit: int = 5) -> list[dict[str, Any]]:
    with _connect() as conn:
        try:
            rows = conn.execute(
                "SELECT d.* FROM docs d JOIN docs_fts f ON d.id=f.rowid "
                "WHERE docs_fts MATCH ? LIMIT ?",
                (_fts_query(query), limit * 3),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT * FROM docs WHERE chunk LIKE ? LIMIT ?", (f"%{query}%", limit * 3)
            ).fetchall()
    scored = []
    ql = query.lower()
    for r in rows:
        score = r["chunk"].lower().count(ql[:20]) or 1
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        {"path": r["path"], "position": r["position"], "chunk": r["chunk"][:400]}
        for _, r in scored[:limit]
    ]


def indexed_root() -> str | None:
    with _connect() as conn:
        row = conn.execute("SELECT path FROM docs LIMIT 1").fetchone()
    if not row:
        return None
    # root is the common prefix; simplest: store nothing extra — derive from first path
    return str(Path(row["path"]).parent)


@tool_registry.register(
    category="memory",
    risk_level="low",
    emoji="📚",
    params_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords to find in the indexed documents"},
            "limit": {"type": "integer", "description": "Max chunks (default 5)"},
        },
        "required": ["query"],
    },
)
class DocSearchTool(ToolBase):
    """Search the user's indexed local documents (local RAG)."""

    name = "doc.search"
    description = (
        "Search the user's local document library (previously indexed via "
        "doc.index). Returns matching text chunks with file paths — use for "
        "'我文档里关于X是怎么说的' questions, then cite the file path."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(success=False, error="query is required")
        try:
            limit = max(1, min(int(args.get("limit", 5)), 10))
        except (TypeError, ValueError):
            limit = 5
        results = await asyncio.to_thread(search_docs, query, limit)
        if not results:
            return ToolResult(success=True, output=f"No document chunks matched '{query}'.")
        lines = [f"Found {len(results)} chunk(s):"]
        for r in results:
            lines.append(f"\n[{r['path']} @offset {r['position']}]\n{r['chunk']}")
        return ToolResult(success=True, output="\n".join(lines))


def _doc_index_check_fn(args: dict[str, Any]) -> tuple[bool, str]:
    """Pre-execution parameter check for doc.index.

    Shape only (check_fn gets no context): the workspace/sandbox-whitelist
    containment stays in execute().  Here we reject non-strings, empty
    paths, UNC forms, control characters, and runaway length — unlike
    file.delete, an absolute path is legitimate here (workspace roots are
    absolute).
    """
    path = args.get("path")
    if not isinstance(path, str):
        return False, "path must be a string"
    if not path.strip():
        return False, "path is required"
    if len(path) > 1024:
        return False, "path is too long (max 1024 characters)"
    if path.startswith("\\\\") or path.startswith("//"):
        return False, "UNC paths are not allowed"
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in path):
        return False, "path must not contain control characters"
    return True, ""


@tool_registry.register(
    category="memory",
    risk_level="high",
    emoji="🗂",
    check_fn=_doc_index_check_fn,
    params_schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Directory to index — must be within workspace or "
                    "explicitly whitelisted"
                ),
            },
        },
        "required": ["path"],
    },
)
class DocIndexTool(ToolBase):
    """(Re)index a directory of text documents for doc.search (S2: path-constrained)."""

    name = "doc.index"
    description = (
        "Index (or re-index) a directory of text documents so doc.search can "
        "query them. The directory must be within the task workspace or the "
        "sandbox whitelist (temp directories require explicit whitelisting) — "
        "indexing arbitrary system directories is blocked. Junctions/symlinks "
        "pointing outside the allowed area abort the index. "
        "md/txt/csv/code files; skips node_modules/.git/venvs."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        path = str(args.get("path", "")).strip()
        if not path:
            return ToolResult(success=False, error="path is required")

        # S2 security: constrain to workspace or sandbox whitelist
        from pathlib import Path

        candidate = Path(path).resolve()
        allowed = False
        workspace = Path(context.workspace_root).resolve() if context.workspace_root else None
        if workspace and (workspace in candidate.parents or candidate == workspace):
            # workspace root itself is allowed (S2 fix: parents doesn't include self)
            allowed = True
        if not allowed:
            import os as _os

            from packages.security.sandbox_whitelist import SandboxWhitelist
            data_dir = _os.environ.get("ZCODE_DATA_DIR") or str(
                Path(_os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
            )
            sw = SandboxWhitelist(data_dir)
            # bulk-read op: the blanket temp-dir allowance does NOT apply —
            # indexing %TEMP% harvests other apps' transient data; explicit
            # whitelist entry required
            ok, reason = sw.check(str(candidate), allow_temp=False)
            allowed = ok
        if not allowed:
            return ToolResult(
                success=False,
                error=f"path not allowed: '{path}' is outside workspace and sandbox whitelist "
                      f"({reason}). Only user-designated directories can be indexed.",
            )

        # N1: check links against whichever root actually allowed the candidate
        root_allowed = candidate  # default: the candidate itself (whitelist path)
        if workspace and (workspace in candidate.parents or candidate == workspace):
            root_allowed = workspace  # workspace path: check against workspace

        # R1+P1: single guarded traversal — junction detection happens inside
        # index_directory; on any link escape it aborts before touching the DB
        result = await asyncio.to_thread(index_directory, path, root_allowed)
        if "error" in result:
            return ToolResult(success=False, error=result["error"])
        return ToolResult(
            success=True,
            output=(
                f"Indexed {result['files']} files into {result['chunks']} chunks "
                f"in {result['seconds']}s (root: {result['root']})."
            ),
        )

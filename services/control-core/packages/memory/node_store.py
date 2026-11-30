"""Memory Node Store — structured long-term memory (F1-6).

BaiLongma memory-graph pattern, v1 without embeddings: SQLite nodes
(kind/salience/entities/links/hits) + FTS5 trigram full-text (Chinese
substring search works out of the box). Salience decays with time and
grows with hits; a consolidation pass merges near-duplicate nodes for
the same entity. Vector embeddings remain a future upgrade — trigram
FTS already covers the practical recall cases.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DECAY_HALF_LIFE_DAYS = 30.0
_MAX_NODES = 2000


def _db_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "memory_nodes.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextlib.contextmanager
def _connect():
    """Open, yield, commit, and REALLY close (sqlite `with` only commits)."""
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT NOT NULL,
            kind TEXT DEFAULT 'fact',
            salience REAL DEFAULT 1.0,
            entities TEXT DEFAULT '[]',
            links TEXT DEFAULT '[]',
            hits INTEGER DEFAULT 0,
            created_at REAL NOT NULL,
            last_hit REAL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
            content, tokenize='trigram'
        );
        """
    )
    conn.commit()


_ENTITY_RE = re.compile(r"[\u4e00-\u9fff]{2,8}|[A-Za-z][A-Za-z0-9_-]{2,30}")


def extract_entities(text: str, limit: int = 6) -> list[str]:
    """Cheap entity extraction: CJK runs + latin identifiers."""
    seen: list[str] = []
    for hit in _ENTITY_RE.findall(text or ""):
        if hit not in seen and not any(hit in s or s in hit for s in seen):
            seen.append(hit)
        if len(seen) >= limit:
            break
    return seen


def _char_tokens(s: str) -> set[str]:
    return set(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", s))


def _similar(a: str, b: str) -> bool:
    """Token-overlap similarity for merge decisions."""
    ta, tb = _char_tokens(a), _char_tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.7


def remember(content: str, kind: str = "fact", links: list[str] | None = None) -> int:
    """Store a memory node; near-duplicate content (same kind) merges —
    CJK phrases rarely split into shared entities, so content similarity
    alone decides the merge."""
    content = (content or "").strip()[:500]
    if not content:
        return -1
    entities = extract_entities(content)
    now = time.time()
    with _connect() as conn:
        dup = None
        rows = conn.execute(
            "SELECT id, content FROM nodes WHERE kind=? ORDER BY id DESC LIMIT 200",
            (kind,),
        ).fetchall()
        for r in rows:
            if _similar(r["content"], content):
                dup = r["id"]
                break
        if dup is not None:
            conn.execute(
                "UPDATE nodes SET salience=MIN(salience+0.5, 5.0), hits=hits+1, last_hit=? WHERE id=?",
                (now, dup),
            )
            return dup
        cur = conn.execute(
            "INSERT INTO nodes (content, kind, salience, entities, links, created_at, last_hit) "
            "VALUES (?,?,1.0,?,?,?,?)",
            (content, kind, json.dumps(entities, ensure_ascii=False),
             json.dumps(links or [], ensure_ascii=False), now, now),
        )
        conn.execute(
            "INSERT INTO nodes_fts (rowid, content) VALUES (last_insert_rowid(), ?)",
            (content,),
        )
        _prune(conn)
        return cur.lastrowid or -1


def _prune(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) c FROM nodes").fetchone()["c"]
    if count > _MAX_NODES:
        conn.execute(
            "DELETE FROM nodes WHERE id IN (SELECT id FROM nodes ORDER BY salience ASC LIMIT ?)",
            (count - _MAX_NODES,),
        )


def recall(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """FTS5 trigram search, ranked by match + decayed salience."""
    query = (query or "").strip()
    if not query:
        return []
    now = time.time()
    with _connect() as conn:
        rows: list[sqlite3.Row] = []
        # trigram FTS needs >=3-char queries; short Chinese words fall back to LIKE
        like_fallback = lambda: conn.execute(
            "SELECT * FROM nodes WHERE content LIKE ? LIMIT 50", (f"%{query}%",)
        ).fetchall()
        if len(query.replace(" ", "")) >= 3:
            try:
                rows = conn.execute(
                    "SELECT n.* FROM nodes n JOIN nodes_fts f ON n.id=f.rowid "
                    "WHERE nodes_fts MATCH ? LIMIT 50",
                    (_fts_query(query),),
                ).fetchall()
                if not rows:
                    rows = like_fallback()
            except sqlite3.OperationalError:
                rows = like_fallback()
        else:
            rows = like_fallback()
        scored = []
        for r in rows:
            age_days = max(0.0, (now - r["created_at"]) / 86400)
            salience = float(r["salience"]) * (0.5 ** (age_days / _DECAY_HALF_LIFE_DAYS))
            scored.append((salience + r["hits"] * 0.1, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [
            {
                "content": r["content"], "kind": r["kind"],
                "salience": round(float(r["salience"]), 2),
                "entities": json.loads(r["entities"] or "[]"),
            }
            for _, r in scored[:limit]
        ]


def _fts_query(query: str) -> str:
    """Build a safe FTS5 phrase query (quote everything)."""
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9 ]", " ", query)
    parts = [f'"{p}"' for p in cleaned.split() if p] or ['"*"']
    return " OR ".join(parts)


def consolidate() -> dict[str, int]:
    """Periodic maintenance: merge duplicate-kind noise, drop dead ones."""
    merged = dropped = 0
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, content, kind FROM nodes ORDER BY salience DESC"
        ).fetchall()
        content_by_id = {r["id"]: r["content"] for r in rows}
        kept_by_kind: dict[str, list[int]] = {}
        for r in rows:
            merged_into = None
            for other_id in kept_by_kind.get(r["kind"], []):
                if _similar(content_by_id.get(other_id, ""), r["content"]):
                    merged_into = other_id
                    break
            if merged_into is not None:
                conn.execute(
                    "UPDATE nodes SET salience=MIN(salience+0.3,5.0), last_hit=? WHERE id=?",
                    (time.time(), merged_into),
                )
                conn.execute("DELETE FROM nodes WHERE id=?", (r["id"],))
                content_by_id.pop(r["id"], None)
                merged += 1
            else:
                kept_by_kind.setdefault(r["kind"], []).append(r["id"])
        cutoff = time.time() - 90 * 86400
        cur = conn.execute(
            "DELETE FROM nodes WHERE salience < 0.3 AND created_at < ? AND hits = 0",
            (cutoff,),
        )
        dropped = cur.rowcount or 0
    return {"merged": merged, "dropped": dropped}


def stats() -> dict[str, Any]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) n, COALESCE(AVG(salience),0) avg_sal FROM nodes"
        ).fetchone()
        kinds = dict(conn.execute("SELECT kind, COUNT(*) FROM nodes GROUP BY kind").fetchall())
    return {"nodes": row["n"], "avg_salience": round(row["avg_sal"], 2), "kinds": kinds}

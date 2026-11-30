"""Checkpoint Manager — automatic pre-write snapshots with restore.

Adapted from Hermes Agent's tools/checkpoint_manager.py (MIT license), which
uses a shadow git store. We keep the same guarantees with a plain manifest +
copy store (no git dependency, no subprocess, Windows-safe):

- ``snapshot``  copy the *current* versions of the files a step is about to
                write into ``<data>/checkpoints/<task_id>/<seq>-<slug>/``.
                Files that don't exist yet are simply not recorded — restoring
                then removes nothing (we never delete on restore).
- ``restore``   copy files back. Before restoring, take a safety snapshot so
                the restore itself can be undone (Hermes "undo the undo").
- ``list_checkpoints`` manifest summaries for UI/LLM.

Snapshots are transparent infrastructure: the LLM sees them only through the
``checkpoint`` tool (list/restore), never the store layout itself.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

MAX_CHECKPOINTS_PER_TASK = 20
_MAX_FILE_BYTES = 10 * 1024 * 1024  # skip files larger than 10MB (Hermes parity)
_SAFETY_LABEL = "pre-restore-safety"


def _default_base_dir() -> Path:
    import os
    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "checkpoints"


def _slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", text).strip("-")
    return (s or "ckpt")[:40]


class CheckpointManager:
    def __init__(self, base_dir: Path | None = None) -> None:
        self._base = Path(base_dir) if base_dir else _default_base_dir()
        self._base.mkdir(parents=True, exist_ok=True)

    # ── snapshot ────────────────────────────────────────────────────

    def snapshot(self, task_id: str, label: str, files: list[str]) -> str | None:
        """Snapshot the current on-disk state of ``files``.

        Only files that exist and are within the size cap are recorded.
        Returns the checkpoint id, or None when nothing could be snapshotted
        (caller treats that as a no-op, never an error).
        """
        task_dir = self._base / _slug(task_id)
        entries: list[dict[str, Any]] = []
        for raw in files:
            try:
                src = Path(raw)
                if not src.is_file():
                    continue
                if src.stat().st_size > _MAX_FILE_BYTES:
                    continue
                stored = hashlib.sha256(str(src).encode("utf-8", "replace")).hexdigest()[:20] + src.suffix
                dst = task_dir / "files" / stored
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                entries.append({
                    "original": str(src),
                    "stored": stored,
                    "sha256": _sha256(dst),
                    "size": src.stat().st_size,
                })
            except Exception:
                continue  # best-effort: one unreadable file never fails a step
        if not entries:
            return None

        ckpt_id = f"{int(time.time())}-{_slug(label)}"
        ckpt_dir = task_dir / ckpt_id
        manifest = {
            "id": ckpt_id,
            "task_id": task_id,
            "label": label,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "files": entries,
        }
        try:
            # entries were written into task_dir/files; move into ckpt dir
            staging = task_dir / "files"
            ckpt_dir.mkdir(parents=True, exist_ok=True)
            final_files = ckpt_dir / "files"
            if final_files.exists():
                shutil.rmtree(final_files)
            shutil.move(str(staging), str(final_files))
            (ckpt_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            return None
        self._prune(task_dir)
        return ckpt_id

    # ── list / restore ──────────────────────────────────────────────

    def list_checkpoints(self, task_id: str) -> list[dict[str, Any]]:
        task_dir = self._base / _slug(task_id)
        out: list[dict[str, Any]] = []
        if not task_dir.exists():
            return out
        for mf in sorted(task_dir.glob("*/manifest.json"), reverse=True):
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
                out.append({
                    "id": m.get("id"),
                    "label": m.get("label"),
                    "ts": m.get("ts"),
                    "file_count": len(m.get("files", [])),
                    "files": [f.get("original") for f in m.get("files", [])][:10],
                })
            except Exception:
                continue
        return out

    def restore(self, task_id: str, checkpoint_id: str) -> dict[str, Any]:
        """Restore a checkpoint's files. Takes a safety snapshot first."""
        task_dir = self._base / _slug(task_id)
        ckpt_dir = task_dir / checkpoint_id
        manifest_p = ckpt_dir / "manifest.json"
        if not manifest_p.is_file():
            return {"success": False, "error": f"checkpoint not found: {checkpoint_id}"}
        try:
            manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        except Exception as e:
            return {"success": False, "error": f"corrupt manifest: {e}"}

        entries = manifest.get("files", [])
        # undo-the-undo: snapshot current state of the same files first
        self.snapshot(task_id, _SAFETY_LABEL, [e["original"] for e in entries])

        restored: list[str] = []
        errors: list[str] = []
        for e in entries:
            try:
                src = ckpt_dir / "files" / e["stored"]
                dst = Path(e["original"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                restored.append(str(dst))
            except Exception as exc:
                errors.append(f"{e['original']}: {exc}")
        return {
            "success": not errors,
            "restored": restored,
            "errors": errors,
            "checkpoint_id": checkpoint_id,
        }

    # ── housekeeping ────────────────────────────────────────────────

    def _prune(self, task_dir: Path) -> None:
        ckpts = sorted(
            (d for d in task_dir.iterdir() if d.is_dir() and (d / "manifest.json").is_file()),
            key=lambda d: d.name, reverse=True,
        )
        for old in ckpts[MAX_CHECKPOINTS_PER_TASK:]:
            try:
                shutil.rmtree(old)
            except Exception:
                pass


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except Exception:
        return ""
    return h.hexdigest()


_manager: CheckpointManager | None = None


def get_checkpoint_manager() -> CheckpointManager:
    global _manager
    if _manager is None:
        _manager = CheckpointManager()
    return _manager

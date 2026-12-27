"""Incremental, content-addressed backup store (v1.2).

Design goals
------------
* Never re-backup an unchanged file: each logical target keeps a fingerprint (SHA-256)
  of its last backed-up content. If identical, backup is a no-op.
* Deduplicate on disk via content-addressed storage (backups/cas/<ab>/<sha256>): many
  versions / targets with identical bytes share one blob.
* Keep a bounded per-target version history so any previous version can be restored.
* Deletion / archiving never destroys backups; deletions are recorded in an append-only
  audit log (state/deletions.jsonl) and removed sessions may be archived once on disk.

Backward compatibility: legacy backups/{db,jsonl,skills,files,repairs}/ directories are
left untouched; new incremental backups go under backups/cas + backups/archive, with
the index at state/backup_index.json.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from .paths import atomic_write_bytes, atomic_write_text, sha256_file

_LOCK = threading.RLock()
DEFAULT_KEEP = 20


def _index_path(base_dir: Path) -> Path:
    return Path(base_dir) / "state" / "backup_index.json"


def _deletions_path(base_dir: Path) -> Path:
    return Path(base_dir) / "state" / "deletions.jsonl"


def _load_index(base_dir: Path) -> dict:
    fp = _index_path(base_dir)
    if fp.is_file():
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                return data
        except Exception:
            pass
    return {"version": 2, "entries": {}}


def _save_index(base_dir: Path, idx: dict) -> None:
    fp = _index_path(base_dir)
    fp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(str(fp), json.dumps(idx, ensure_ascii=False, indent=2))


def cas_path(base_dir: Path, sha: str) -> Path:
    return Path(base_dir) / "backups" / "cas" / sha[:2] / sha


def _put_cas(base_dir: Path, data: bytes, sha: str) -> Path:
    dst = cas_path(base_dir, sha)
    if dst.is_file() and sha256_file(str(dst)) == sha:
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(str(dst), data)
    return dst


def _prune_history(idx: dict, key: str, keep: int) -> None:
    ent = idx["entries"].get(key)
    if not ent:
        return
    hist = ent.get("history") or []
    if len(hist) > keep:
        ent["history"] = hist[-keep:]


def backup_bytes(
    base_dir: Path,
    logical_key: str,
    data: bytes,
    *,
    source: str = "",
    keep: int = DEFAULT_KEEP,
) -> dict:
    """Back up raw bytes only when content differs from the last backup of logical_key.

    Returns {"changed": bool, "sha": str, "size": int, "path": str}.
    """
    base_dir = Path(base_dir)
    sha = hashlib.sha256(data).hexdigest()
    with _LOCK:
        idx = _load_index(base_dir)
        ent = idx["entries"].get(logical_key) or {}
        if ent.get("last_sha") == sha and cas_path(base_dir, sha).is_file():
            return {"changed": False, "sha": sha, "size": len(data), "path": str(cas_path(base_dir, sha))}
        p = _put_cas(base_dir, data, sha)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        hist = list(ent.get("history") or [])
        # avoid duplicate identical consecutive history entries
        if not hist or hist[-1].get("sha") != sha:
            hist.append({"sha": sha, "size": len(data), "at": now, "source": source})
        idx["entries"][logical_key] = {
            "last_sha": sha,
            "last_size": len(data),
            "last_at": now,
            "source": source,
            "cas": str(p.relative_to(base_dir)).replace("\\", "/"),
            "history": hist,
        }
        _prune_history(idx, logical_key, keep)
        _save_index(base_dir, idx)
        return {"changed": True, "sha": sha, "size": len(data), "path": str(p)}


def backup_file(
    base_dir: Path,
    logical_key: str,
    src_path: str | os.PathLike,
    *,
    source: str = "",
    keep: int = DEFAULT_KEEP,
) -> dict:
    """Back up a file by content fingerprint (no-op when unchanged)."""
    try:
        data = Path(src_path).read_bytes()
    except OSError:
        return {"changed": False, "sha": "", "size": 0, "path": ""}
    return backup_bytes(base_dir, logical_key, data, source=source or str(src_path), keep=keep)


def backup_db_snapshot(
    base_dir: Path,
    logical_key: str,
    db_path: str,
    *,
    source: str = "",
    keep: int = DEFAULT_KEEP,
) -> dict:
    """Consistent WAL-safe SQLite backup, then content-addressed incremental store.

    Uses SQLite's online backup() API into a temp file so a running client's WAL is
    handled safely; if the resulting bytes equal the last backup, nothing is written.
    """
    fd, tmp = tempfile.mkstemp(prefix="wbms_db_bak_", suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=20)
        dst = sqlite3.connect(tmp)
        try:
            with dst.backup(src):
                pass
        finally:
            dst.close()
            src.close()
        return backup_file(base_dir, logical_key, tmp, source=source or db_path, keep=keep)
    except Exception:
        return {"changed": False, "sha": "", "size": 0, "path": "", "error": "db snapshot failed"}
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def record_deletion(
    base_dir: Path,
    *,
    sid: str,
    title: str = "",
    origin: str = "",
    deleted_at: Optional[int] = None,
    archived: bool = False,
    transcript_backup: Optional[dict] = None,
) -> None:
    """Append-only audit record for a propagated deletion / archive.

    The actual previous content is safe in cas/ (written before modification), so we do
    not copy it again unless transcript_backup is explicitly supplied.
    """
    base_dir = Path(base_dir)
    fp = _deletions_path(base_dir)
    fp.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sid": sid,
        "title": title or "",
        "origin": origin or "",
        "deleted_at": deleted_at,
        "archived": bool(archived),
        "transcript_sha": (transcript_backup or {}).get("sha") or "",
    }
    with _LOCK:
        with open(fp, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def restore_version(base_dir: Path, logical_key: str, dst_path: str | os.PathLike, index: int = -1) -> bool:
    """Restore a specific historical version (default: most recent) of logical_key."""
    base_dir = Path(base_dir)
    idx = _load_index(base_dir)
    ent = idx["entries"].get(logical_key)
    if not ent:
        return False
    hist = ent.get("history") or []
    if not hist:
        return False
    sha = hist[index].get("sha")
    if not sha:
        return False
    src = cas_path(base_dir, sha)
    if not src.is_file():
        return False
    shutil.copy2(str(src), str(dst_path))
    return True


def list_backups(base_dir: Path) -> list[dict]:
    """Summary of incremental backups for UI / diagnostics."""
    idx = _load_index(base_dir)
    out = []
    for key, ent in sorted(idx["entries"].items()):
        out.append(
            {
                "key": key,
                "last_sha": ent.get("last_sha", "")[:12],
                "last_size": ent.get("last_size", 0),
                "last_at": ent.get("last_at", ""),
                "versions": len(ent.get("history") or []),
            }
        )
    return out


def gc_cas(base_dir: Path) -> int:
    """Delete CAS blobs no longer referenced by any logical target's history.

    Safe: only touches backups/cas/, never legacy backup dirs or account data.
    """
    base_dir = Path(base_dir)
    idx = _load_index(base_dir)
    referenced = set()
    for ent in idx["entries"].values():
        for h in ent.get("history") or []:
            if h.get("sha"):
                referenced.add(h["sha"])
        if ent.get("last_sha"):
            referenced.add(ent["last_sha"])
    cas_root = base_dir / "backups" / "cas"
    removed = 0
    if cas_root.is_dir():
        for fp in cas_root.glob("*/*"):
            if fp.is_file() and fp.name not in referenced:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed

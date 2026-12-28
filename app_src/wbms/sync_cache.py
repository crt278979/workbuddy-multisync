"""Incremental sync fingerprint cache (v1.2).

Avoids re-merging / re-validating / re-writing every session on every startup or sync.

For each session id we remember:
  * src_sig: fingerprint of all source transcript files + metadata row that produced
    the canonical merged transcript.
  * dst: per-target fingerprint of the file and DB row we last wrote.

A session is skipped when the source fingerprint is unchanged AND every target's current
file/row fingerprint still matches what we last wrote (i.e. nobody edited it externally).
Any mismatch falls back to the full, safe merge path. The cache is only flushed after a
sync completes without errors, so a failed/aborted run never records a half-written state.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Optional

from .paths import atomic_write_text

META_KEYS = (
    "updated_at",
    "last_activity_at",
    "deleted_at",
    "title",
    "custom_title",
    "status",
    "model",
    "context_window",
    "cwd",
    "user_id",
    "visibility",
    "transport",
    "space_id",
)


def _file_stamp(path: Optional[str]) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return ""


def dir_stamp(root: Optional[str]) -> str:
    """Fingerprint of a companion/child directory tree (cheap: size + mtime_ns)."""
    if not root or not os.path.isdir(root):
        return ""
    parts = []
    for r, ds, fs in os.walk(root):
        ds.sort()
        for f in sorted(fs):
            fp = os.path.join(r, f)
            rel = os.path.relpath(fp, root).replace("\\", "/")
            parts.append(f"{rel}={_file_stamp(fp)}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def source_signature(locs_by_pk: dict, ref_row: dict, companion_map: dict) -> str:
    """Hash of everything that affects the canonical merged transcript for a session."""
    parts: list[str] = []
    for pk in sorted(locs_by_pk):
        for loc in locs_by_pk[pk]:
            parts.append(
                f"{pk}|{loc.get('project_dir') or ''}|{_file_stamp(loc.get('main_path'))}"
                f"|{_file_stamp(loc.get('acp_file'))}|{_file_stamp(loc.get('rollback_file'))}"
                f"|{dir_stamp(loc.get('child_dir'))}"
            )
    for rel in sorted(companion_map):
        src_abs, src_mtime = companion_map[rel]
        parts.append(f"comp|{rel}|{_file_stamp(src_abs)}")
    meta = [str(ref_row.get(k) or "") for k in META_KEYS]
    payload = json.dumps([meta, parts], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def target_file_stamp(target_dirs: list[str], sid: str) -> str:
    return "|".join(_file_stamp(os.path.join(d, f"{sid}.jsonl")) for d in target_dirs)


def row_stamp(row: Optional[dict]) -> str:
    if not row:
        return ""
    return json.dumps([str(row.get(k) or "") for k in META_KEYS], ensure_ascii=False)


class SyncCache:
    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)
        self.fp = self.base_dir / "state" / "sync_manifest.json"
        self.entries: dict[str, dict] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if self.fp.is_file():
            try:
                data = json.loads(self.fp.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                    self.entries = data["sessions"]
            except Exception:
                self.entries = {}

    def get(self, sid: str) -> Optional[dict]:
        return self.entries.get(sid)

    def set(self, sid: str, src_sig: str, dst: dict, last_ms: Optional[float] = None) -> None:
        prev = self.entries.get(sid) or {}
        entry = {"src_sig": src_sig, "dst": dst}
        ms = last_ms if last_ms is not None else prev.get("last_ms")
        if isinstance(ms, (int, float)) and ms > 0:
            entry["last_ms"] = round(float(ms), 2)
        self.entries[sid] = entry
        self._dirty = True

    def note_timing(self, sid: str, ms: float) -> None:
        """Record the measured processing duration of a session (EMA) for ETA estimation."""
        ms = max(0.2, float(ms))
        ent = self.entries.get(sid)
        if ent is None:
            self.entries[sid] = {"src_sig": "", "dst": {}, "last_ms": round(ms, 2)}
        else:
            old = ent.get("last_ms")
            if isinstance(old, (int, float)) and old > 0:
                ent["last_ms"] = round(old * 0.5 + ms * 0.5, 2)
            else:
                ent["last_ms"] = round(ms, 2)
        self._dirty = True

    def drop(self, sid: str) -> None:
        if sid in self.entries:
            self.entries.pop(sid, None)
            self._dirty = True

    def flush(self) -> bool:
        """Atomically persist cache; returns True if written."""
        if not self._dirty:
            return False
        self.fp.parent.mkdir(parents=True, exist_ok=True)
        # Keep cache bounded: drop entries not touched in the last 30 days via dst timestamps
        atomic_write_text(str(self.fp), json.dumps({"version": 2, "sessions": self.entries}, ensure_ascii=False))
        self._dirty = False
        return True

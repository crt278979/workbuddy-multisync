"""Safe SQLite access: consistent snapshots via backup API, transactional writes."""
from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import tempfile
import time
from typing import Iterable, Optional

# Official installSession (Fr / oi) metadata whitelist translated to SQLite column names,
# intersected dynamically with each target DB's PRAGMA table_info(sessions).
SESSION_COPY_COLS = [
    "title",
    "custom_title",
    "status",
    "created_at",
    "updated_at",
    "last_activity_at",
    "is_playground",
    "source_mode",
    "is_background_automation",
    "mode",
    "model",
    "expert_id",
    "expert_locale",
    "expert_runtime_identity",
    "expert_marketplace",
    "permission_mode",
    "use_sandbox_cli",
    "plugin_context_json",
    "addon_selection",
    "session_settings",
    "last_user_prompt_expert_selection",
    "context_window",
    "thought_level",
]

IDLE_STATUS_MAP = {"working", "running", "streaming", "pending", "active", "in_progress"}


def table_columns(con: sqlite3.Connection, table: str, schema: str = "main") -> list[str]:
    rows = con.execute(f"PRAGMA {schema}.table_info('{table}')").fetchall()
    return [r[1] for r in rows]


def table_exists(con: sqlite3.Connection, table: str, schema: str = "main") -> bool:
    row = con.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def snapshot_db(src_db_path: str, dst_db_path: str, timeout_s: float = 20.0) -> str:
    """Create a consistent standalone snapshot of a possibly-running SQLite DB.

    Uses SQLite online backup API (WAL-safe). Falls back to copying db+wal+shm triple
    to temp if read-only open is unavailable. Returns dst_db_path.
    """
    os.makedirs(os.path.dirname(dst_db_path), exist_ok=True)
    if os.path.exists(dst_db_path):
        os.unlink(dst_db_path)
    src = None
    dst = None
    try:
        src = sqlite3.connect(f"file:{src_db_path}?mode=ro", uri=True, timeout=timeout_s)
        src.execute("PRAGMA busy_timeout = 15000")
        dst = sqlite3.connect(dst_db_path)
        with dst:
            src.backup(dst, pages=1024)
        dst.close()
        src.close()
        return dst_db_path
    except Exception:
        if dst is not None:
            with contextlib.suppress(Exception):
                dst.close()
        if src is not None:
            with contextlib.suppress(Exception):
                src.close()
        # Fallback: copy triple into a temp dir, then backup from the copy
        tmpdir = tempfile.mkdtemp(prefix="wbms_db_fallback_")
        try:
            tdb = os.path.join(tmpdir, "workbuddy.db")
            shutil.copy2(src_db_path, tdb)
            for ext in ("-wal", "-shm"):
                if os.path.exists(src_db_path + ext):
                    shutil.copy2(src_db_path + ext, tdb + ext)
            con_c = sqlite3.connect(tdb, timeout=10)
            con_d = sqlite3.connect(dst_db_path)
            with con_d:
                con_c.backup(con_d)
            con_c.close()
            con_d.close()
            return dst_db_path
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def open_rw(db_path: str, timeout_s: float = 15.0) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=timeout_s, isolation_level=None)
    con.execute(f"PRAGMA busy_timeout = {int(timeout_s * 1000)}")
    return con


@contextlib.contextmanager
def write_tx(db_path: str, timeout_s: float = 15.0):
    con = open_rw(db_path, timeout_s=timeout_s)
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        with contextlib.suppress(Exception):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def integrity_check(db_path: str, full: bool = False) -> tuple[bool, str]:
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        pragma = "PRAGMA integrity_check" if full else "PRAGMA quick_check"
        row = con.execute(pragma).fetchone()
        val = row[0] if row else "unknown"
        return (val == "ok"), str(val)
    except Exception as e:
        return False, str(e)
    finally:
        if con is not None:
            con.close()


def build_session_row_for_target(
    src_row: dict,
    target_uid: str,
    target_cols: list[str],
    target_col_info: dict,
    sid: str,
    effective_cwd: str,
    status_override: Optional[str] = None,
    space_id: Optional[str] = None,
) -> dict:
    """Build a dict of column->value for upserting into target sessions table."""
    norm_cwd = effective_cwd.replace("\\", "/")
    status = status_override if status_override is not None else src_row.get("status")
    if status in IDLE_STATUS_MAP or not status:
        status = "completed"

    base: dict = {}
    for c in SESSION_COPY_COLS:
        if c in target_cols and c in src_row:
            base[c] = src_row.get(c)
    # status forced to idle-safe value
    if "status" in target_cols:
        base["status"] = status

    base.update(
        {
            "id": sid,
            "cwd": norm_cwd,
            "user_id": target_uid,
            "transport": "local",
            "unread": 0,
            "deleted_at": None,
            "project_id": None,
            "buddy_snapshot_id": None,
            "buddy_binding_json": None,
            "agent_dirty": None,
            "agent_dirty_at": None,
            "agent_last_synced": None,
            "space_id": space_id,
        }
    )
    # Only keep columns that actually exist on target
    row = {k: v for k, v in base.items() if k in target_cols}
    # Fill required NOT NULL columns with defaults if missing
    now_ms = int(time.time() * 1000)
    for c in target_cols:
        if c in row and row[c] is not None:
            continue
        info = target_col_info.get(c, {})
        notnull = info.get("notnull", 0)
        default = info.get("dflt_value")
        if notnull and default is None and c not in row:
            if c in ("created_at", "updated_at", "last_activity_at"):
                row[c] = now_ms
            elif c in ("is_playground", "is_background_automation", "use_sandbox_cli", "unread"):
                row[c] = 0
            elif c == "status":
                row[c] = status or "completed"
            elif c == "transport":
                row[c] = "local"
            elif c == "cwd":
                row[c] = norm_cwd
            elif c == "user_id":
                row[c] = target_uid
            elif c != "id":
                row[c] = ""
    return row


def upsert_session_row(con: sqlite3.Connection, row: dict, preserve_on_update: Iterable[str] = ()) -> str:
    sid = row["id"]
    exists = con.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is not None
    preserve = set(preserve_on_update)
    if exists:
        upd = {k: v for k, v in row.items() if k not in ("id",) and k not in preserve}
        if upd:
            set_clause = ", ".join(f'"{k}"=?' for k in upd)
            params = list(upd.values()) + [sid]
            con.execute(f"UPDATE sessions SET {set_clause} WHERE id=?", params)
        return "updated"
    else:
        cols = list(row.keys())
        col_list = ", ".join(f'"{c}"' for c in cols)
        qmarks = ", ".join("?" for _ in cols)
        con.execute(f"INSERT INTO sessions ({col_list}) VALUES ({qmarks})", [row[c] for c in cols])
        return "inserted"

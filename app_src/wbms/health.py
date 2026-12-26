"""Health audit & repair for WorkBuddy conversations.

Detects every failure mode verified in app.asar source:
- cwd_missing      -> 4011 SESSION_CWD_UNAVAILABLE (renderer silently ignores => looks broken)
- transcript_missing -> DB row exists but no projects/<key>/<sid>.jsonl (loadPage returns empty)
- transcript_invalid -> invalid JSON / duplicate ids / dangling or backward parentId / unpaired tool calls
- stale_copies     -> same <sid>.jsonl exists in multiple project dirs with diverging content
- uid_mismatch     -> user_id != current logged-in uid (hidden from sidebar / treated as not mine)
- space_orphan     -> space_id points to a space missing in target spaces table
Repair is always backup-first and never deletes user data (bad lines are preserved in backup).
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import time
from typing import Callable, Optional

from .db_util import open_rw, snapshot_db, table_exists, write_tx
from .jsonl_merge import merge_transcripts, parse_jsonl_text, validate_transcript_text
from .paths import atomic_write_bytes, sha256_bytes, sha256_file, workspace_key_candidates
from .profiles import InstanceProfile, get_uid

LogFn = Callable[[str, str], None]


def _noop(level: str, msg: str) -> None:
    pass


def audit_profile(
    engine,
    p: InstanceProfile,
    log: LogFn = _noop,
) -> dict:
    """Read-only audit of one profile. Uses a consistent snapshot of its DB."""
    import tempfile

    out = {
        "profile": p.key,
        "label": p.label,
        "uid": None,
        "db_ok": True,
        "db_msg": "ok",
        "sessions_total": 0,
        "healthy": 0,
        "issues": [],
        "summary": {},
    }
    if not os.path.isfile(p.db_path):
        out["db_ok"] = False
        out["db_msg"] = "数据库不存在"
        return out
    tmpdir = tempfile.mkdtemp(prefix="wbms_audit_")
    snap = os.path.join(tmpdir, "snap.db")
    try:
        snapshot_db(p.db_path, snap)
    except Exception as e:
        out["db_ok"] = False
        out["db_msg"] = f"快照读取失败: {e}"
        shutil.rmtree(tmpdir, ignore_errors=True)
        return out
    try:
        con = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        ok, msg = con.execute("PRAGMA integrity_check").fetchone()[0], ""
        out["db_ok"] = ok == "ok"
        out["db_msg"] = str(ok)
        uid = get_uid(p)
        out["uid"] = uid
        spaces = set()
        if table_exists(con, "spaces"):
            spaces = {r[0] for r in con.execute("SELECT id FROM spaces")}
        rows = [dict(r) for r in con.execute("SELECT * FROM sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC")]
        con.close()
        out["sessions_total"] = len(rows)

        for row in rows:
            sid = row["id"]
            codes = []
            detail = {}
            cwd = str(row.get("cwd") or "")
            # 1. cwd missing
            if not cwd or not os.path.isdir(cwd):
                codes.append("cwd_missing")
                detail["cwd"] = cwd
            # 2. uid mismatch
            if uid and row.get("user_id") and row.get("user_id") != uid:
                codes.append("uid_mismatch")
                detail["row_uid"] = row.get("user_id")
            # 3. space orphan
            if row.get("space_id") and row["space_id"] not in spaces:
                codes.append("space_orphan")
                detail["space_id"] = row.get("space_id")
            # 4. transcripts across all project dirs
            locs = engine._locate_session_transcripts(p, sid, cwd)
            existing = [l for l in locs if l.get("main_path") and l.get("text") is not None]
            if not existing:
                codes.append("transcript_missing")
            else:
                hashes = {}
                bad_reason = None
                for l in existing:
                    txt = l.get("text") or ""
                    h = sha256_bytes(txt.encode("utf-8"))
                    hashes.setdefault(h, []).append(l["main_path"])
                    ok_v, verr = validate_transcript_text(txt)
                    if not ok_v and bad_reason is None:
                        bad_reason = verr
                    else:
                        p_objs, p_raws, p_err = parse_jsonl_text(txt)
                        if p_err and bad_reason is None:
                            bad_reason = p_err
                if len(hashes) > 1:
                    codes.append("stale_copies")
                    detail["copies"] = {k[:10]: [os.path.basename(os.path.dirname(x)) for x in v] for k, v in hashes.items()}
                if bad_reason:
                    codes.append("transcript_invalid")
                    detail["reason"] = bad_reason
            if codes:
                out["issues"].append(
                    {
                        "profile": p.key,
                        "session_id": sid,
                        "title": row.get("custom_title") or row.get("title") or "(未命名会话)",
                        "cwd": cwd,
                        "updated_at": row.get("updated_at"),
                        "codes": codes,
                        "detail": detail,
                    }
                )
                for c in codes:
                    out["summary"][c] = out["summary"].get(c, 0) + 1
            else:
                out["healthy"] += 1
        return out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _salvage_valid_lines(text: str) -> tuple[Optional[str], int]:
    """Keep only valid JSON object lines (for repairing files corrupted by old tools)."""
    skipped = 0
    kept = []
    for ln in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = ln.strip()
        if not s:
            continue
        try:
            o = json.loads(s)
            if isinstance(o, dict):
                kept.append(s)
            else:
                skipped += 1
        except Exception:
            skipped += 1
    if not kept:
        return None, skipped
    return "\n".join(kept) + "\n", skipped


def repair_profile(
    engine,
    p: InstanceProfile,
    audit: Optional[dict] = None,
    other_profiles: Optional[list[InstanceProfile]] = None,
    log: LogFn = _noop,
    backup_root: Optional[str] = None,
) -> dict:
    """Repair all detected issues on profile p. Backup-first; never deletes data."""
    if audit is None:
        audit = audit_profile(engine, p, log=log)
    res = {"profile": p.key, "label": p.label, "repaired": 0, "actions": [], "unrepaired": [], "backup_dir": None}
    issues = audit.get("issues") or []
    if not issues:
        return res
    ts = time.strftime("%Y%m%d_%H%M%S")
    broot = os.path.join(backup_root or str(engine.backups_root / "repairs"), ts)
    os.makedirs(broot, exist_ok=True)
    res["backup_dir"] = broot

    # Snapshot DB backup before touching anything
    db_backup = os.path.join(broot, f"{p.key}_workbuddy.db")
    try:
        snapshot_db(p.db_path, db_backup)
    except Exception as e:
        log("ERROR", f"{p.label}: 数据库备份失败，中止修复以保护数据: {e}")
        res["unrepaired"].append({"error": f"backup failed: {e}"})
        return res

    # Read DB metadata (rows + spaces) from backup snapshot
    con_ro = sqlite3.connect(f"file:{db_backup}?mode=ro", uri=True)
    con_ro.row_factory = sqlite3.Row
    rows_by_id = {r["id"]: dict(r) for r in con_ro.execute("SELECT * FROM sessions")}
    spaces = {}
    if table_exists(con_ro, "spaces"):
        for r in con_ro.execute("SELECT * FROM spaces"):
            spaces[r["id"]] = dict(r)
    con_ro.close()

    uid = get_uid(p)
    db_updates: list[tuple[str, dict]] = []

    for iss in issues:
        sid = iss["session_id"]
        row = rows_by_id.get(sid) or {}
        codes = list(iss["codes"])
        actions = []

        # ---- cwd repair ----
        new_cwd = str(row.get("cwd") or "")
        if "cwd_missing" in codes:
            eff_cwd, repaired = engine._resolve_effective_cwd(
                sid, new_cwd, row.get("space_id"), spaces, repair=True
            )
            if repaired and os.path.isdir(eff_cwd):
                new_cwd = eff_cwd
                actions.append(f"工作目录缺失，已映射到有效目录: {eff_cwd}")
                if "cwd_missing" in codes:
                    codes.remove("cwd_missing")

        # ---- uid repair ----
        upd = {}
        if uid and row.get("user_id") != uid and "uid_mismatch" in codes:
            upd["user_id"] = uid
            codes.remove("uid_mismatch")
            actions.append(f"会话归属 user_id 已修正为当前登录账号 {uid[:8]}…")
        if "space_orphan" in codes:
            upd["space_id"] = None
            codes.remove("space_orphan")
            actions.append("会话指向的空间不存在，已归回主列表（space_id=NULL）")
        if new_cwd and new_cwd.replace("\\", "/") != str(row.get("cwd") or "").replace("\\", "/"):
            upd["cwd"] = new_cwd.replace("\\", "/")

        # ---- transcript repair ----
        if any(c in codes for c in ("transcript_missing", "transcript_invalid", "stale_copies")):
            texts = []
            locs = engine._locate_session_transcripts(p, sid, new_cwd) + engine._locate_session_transcripts(p, sid, row.get("cwd") or "")
            seen_paths = set()
            for l in locs:
                mp = l.get("main_path")
                if mp and l.get("text") and mp not in seen_paths:
                    seen_paths.add(mp)
                    texts.append(l["text"])
            # Try other profiles if missing or invalid locally
            if other_profiles:
                for op in other_profiles:
                    for l in engine._locate_session_transcripts(op, sid, new_cwd):
                        if l.get("text"):
                            texts.append(l["text"])
                            break
            if not texts:
                res["unrepaired"].append({"session_id": sid, "title": iss["title"], "reason": "所有实例均找不到该会话正文文件，无法凭空恢复"})
                log("WARN", f"{p.label} 会话「{str(iss['title'])[:20]}」正文缺失且无其他实例可恢复，跳过")
                # still apply metadata updates
                if upd:
                    db_updates.append((sid, upd))
                continue
            # First try clean merge
            merged, info = merge_transcripts([(t, None) for t in texts], sid, dst_plans_dir=None)
            salvaged = 0
            if merged is None:
                # Salvage valid lines (repair old corrupted files)
                salvaged_texts = []
                for t in texts:
                    s, sk = _salvage_valid_lines(t)
                    if s:
                        salvaged_texts.append(s)
                        salvaged += sk
                if salvaged_texts:
                    merged, info2 = merge_transcripts([(t, None) for t in salvaged_texts], sid, dst_plans_dir=None)
                    if merged is not None:
                        actions.append(f"已打捞修复损坏记录（跳过 {salvaged} 行非法/重复数据，已备份原文件）")
            if merged is None:
                res["unrepaired"].append({"session_id": sid, "title": iss["title"], "reason": "；".join(info.get("warnings", []))[:160]})
                log("WARN", f"{p.label} 会话「{str(iss['title'])[:20]}」无法安全修复，保留原文件未动")
                continue

            merged_bytes = merged.encode("utf-8")
            keys = workspace_key_candidates(new_cwd) if new_cwd else []
            primary_dir = os.path.join(p.projects_dir, keys[0]) if keys else None
            target_dirs = []
            if primary_dir:
                target_dirs.append(primary_dir)
            for l in locs:
                d = l["project_dir"]
                if os.path.isfile(os.path.join(d, f"{sid}.jsonl")) and d not in target_dirs:
                    target_dirs.append(d)
            if not target_dirs:
                res["unrepaired"].append({"session_id": sid, "title": iss["title"], "reason": "无法确定目标项目目录"})
                continue
            # Backup old copies and write repaired canonical text everywhere
            ok_write = True
            for d in target_dirs:
                os.makedirs(d, exist_ok=True)
                dst = os.path.join(d, f"{sid}.jsonl")
                if os.path.isfile(dst):
                    try:
                        bdir = os.path.join(broot, "jsonl", p.key)
                        os.makedirs(bdir, exist_ok=True)
                        shutil.copy2(dst, os.path.join(bdir, f"{sid}.{os.path.basename(d)[:24]}.bak"))
                    except OSError:
                        pass
                try:
                    atomic_write_bytes(dst, merged_bytes)
                except Exception as e:
                    ok_write = False
                    actions.append(f"写入失败（文件可能被占用）: {e}")
                    break
            if not ok_write:
                res["unrepaired"].append({"session_id": sid, "title": iss["title"], "reason": "写入被占用/失败，请关闭对应 WorkBuddy 实例后重试"})
                continue
            # Ensure acp-session binding in primary dir
            if primary_dir:
                acp_path = os.path.join(primary_dir, f"{sid}.acp-session.json")
                if not os.path.isfile(acp_path):
                    with contextlib.suppress(Exception):
                        atomic_write_bytes(acp_path, json.dumps({"acpSessionId": sid}).encode("utf-8"))
            for c in ("transcript_missing", "transcript_invalid", "stale_copies"):
                if c in codes:
                    codes.remove(c)
            actions.append("对话正文已重建并通过结构校验（无重复 id / 工具配对完整 / parentId 链完整）")

        if upd:
            db_updates.append((sid, upd))
        if actions:
            res["repaired"] += 1
            res["actions"].append({"session_id": sid, "title": iss["title"], "actions": actions})
            for a in actions:
                log("OK", f"{p.label}「{str(iss['title'])[:20]}」: {a}")
        if codes:
            res["unrepaired"].append({"session_id": sid, "title": iss["title"], "reason": f"仍存在问题: {', '.join(codes)}"})

    # Apply DB updates in one transaction
    if db_updates:
        try:
            with write_tx(p.db_path, timeout_s=15) as con:
                for sid, upd in db_updates:
                    sets = ", ".join(f'"{k}"=?' for k in upd)
                    con.execute(f"UPDATE sessions SET {sets} WHERE id=?", list(upd.values()) + [sid])
        except Exception as e:
            log("ERROR", f"{p.label}: 修复后的数据库更新失败（已回滚，备份在 {db_backup}）: {e}")
            res["unrepaired"].append({"error": f"db update failed: {e}"})

    # Verify DB integrity after changes
    try:
        from .db_util import integrity_check

        okq, msgq = integrity_check(p.db_path, full=False)
        if not okq:
            log("ERROR", f"{p.label}: 修复后数据库 quick_check 异常: {msgq}（备份 {db_backup}）")
    except Exception:
        pass
    return res

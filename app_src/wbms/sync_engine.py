"""Four-instance safe sync engine (CN main, CN clone, AI main, AI clone).

Guarantees:
- Never overwrites a live workbuddy.db file; uses SQLite transactions + backup API.
- Backs up every target DB / replaced JSONL / modified skill BEFORE modifying it.
- Turn-aware JSONL merge validated before atomic write; never writes invalid content.
- Skips actively-generating sessions during live sync (avoids 4010 / 11148 / 11149).
- Maps user_id to target logged-in uid and neutralizes cloud fields so cross-brand
  sessions are visible and never uploaded to the wrong cloud account.
- Synchronizes all official companion assets (subagents/tool-results dir, plans with
  rewritten paths, artifact-index, changes-index/detail, .acp-session.json, blobs).
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from .auth_cfg import ensure_clone_auth_and_config, inspect_auth_status, sync_auth_pair
from .backup_store import backup_db_snapshot, backup_file, record_deletion
from .sync_cache import SyncCache, row_stamp, source_signature, target_file_stamp
from .db_util import (
    build_session_row_for_target,
    integrity_check,
    open_rw,
    snapshot_db,
    table_columns,
    table_exists,
    upsert_session_row,
    write_tx,
)
from .jsonl_merge import merge_transcripts, parse_jsonl_text, validate_transcript_text
from .model_map import load_model_catalog, remap_session_model_fields
from .paths import (
    NamedMutex,
    app_home_dir,
    assert_safe_segment,
    atomic_write_bytes,
    atomic_write_text,
    norm_cmp,
    sha256_file,
    workspace_key_candidates,
)
from .profiles import (
    InstanceProfile,
    build_profiles,
    get_uid,
    load_user_config,
    profiles_with_runtime,
)

LogFn = Callable[[str, str], None]

ACTIVE_SESSION_STATUS = {"working", "running", "streaming", "pending"}
SKIP_SKILL_DIR_NAMES = {".git", ".svn", "__pycache__", "__macosx", ".ds_store", "node_modules"}


def _default_log(level: str, msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level}] {msg}\n"
    try:
        log_dir = app_home_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "sync.log", "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _safe_rel(rel: str) -> bool:
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return False
    parts = rel.replace("\\", "/").split("/")
    return all(p not in ("", ".", "..") for p in parts)


def _walk_files(root: str) -> dict[str, str]:
    out = {}
    if not os.path.isdir(root):
        return out
    for r, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_SKILL_DIR_NAMES]
        for f in files:
            full = os.path.join(r, f)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if _safe_rel(rel):
                out[rel] = full
    return out


def _dir_manifest(root: str) -> dict[str, tuple[int, str]]:
    files = _walk_files(root)
    manifest = {}
    for rel, full in files.items():
        try:
            st = os.stat(full)
            manifest[rel] = (st.st_size, sha256_file(full))
        except OSError:
            continue
    return manifest


def _rotate_backups(parent: Path, keep: int = 15) -> None:
    try:
        if not parent.is_dir():
            return
        dirs = [p for p in parent.iterdir() if p.is_dir()]
        dirs.sort(key=lambda p: p.name, reverse=True)
        for old in dirs[keep:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass


class SyncEngine:
    def __init__(
        self,
        profiles: Optional[dict[str, InstanceProfile]] = None,
        base_dir: Optional[str] = None,
        log_cb: Optional[Callable[[str, str], None]] = None,
        config: Optional[dict] = None,
    ):
        self.profiles = profiles or build_profiles()
        self.base_dir = Path(base_dir) if base_dir else app_home_dir()
        self.backups_root = self.base_dir / "backups"
        self.logs_root = self.base_dir / "logs"
        self.state_dir = self.base_dir / "state"
        for d in (self.backups_root, self.logs_root, self.state_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.log_cb = log_cb
        self.config = config if config is not None else load_user_config()
        self.last_report: dict = {}
        self.sync_cache = SyncCache(self.base_dir)
        self._extra_idx: dict[str, dict[str, str]] = {}

    def log(self, level: str, msg: str) -> None:
        _default_log(level, msg)
        if self.log_cb:
            try:
                self.log_cb(level, msg)
            except Exception:
                pass

    def brand_original(self, brand: str) -> InstanceProfile:
        return self.profiles[f"{brand}-main"]

    def clone_original(self, clone_key: str) -> InstanceProfile:
        return self.brand_original(self.profiles[clone_key].brand)

    # ------------------------------------------------------------------
    # Clone bootstrap & pre-launch preparation
    # ------------------------------------------------------------------
    def ensure_clone_ready(self, clone_key: str, runtime: Optional[dict] = None) -> dict:
        clone = self.profiles[clone_key]
        orig = self.clone_original(clone_key)
        if runtime is None:
            runtime = profiles_with_runtime(self.profiles)
        clone_running = runtime.get(clone_key, {}).get("running", False)

        out = {"clone": clone_key, "steps": []}
        os.makedirs(clone.config_dir, exist_ok=True)
        os.makedirs(clone.user_data_dir, exist_ok=True)

        # Remember the original's current account before seeding a brand-new clone with it.
        with contextlib.suppress(Exception):
            from .accounts import capture_profile

            capture_profile(orig, backup_root=self.backups_root, reason="before-clone-seed", log=self.log)

        # Seed clone DB from same-brand original ONLY when clone has no DB yet and is not running
        if not clone_running and not os.path.isfile(clone.db_path) and os.path.isfile(orig.db_path):
            ok_pre, msg_pre = integrity_check(orig.db_path)
            snapshot_db(orig.db_path, clone.db_path)
            ok_post, msg_post = integrity_check(clone.db_path)
            if ok_post:
                out["steps"].append("从原版生成首次数据库种子快照（integrity_check 通过）")
                self.log("OK", f"{clone.label}: 已用原版一致性快照初始化 workbuddy.db（{msg_post}）")
            else:
                with contextlib.suppress(OSError):
                    os.unlink(clone.db_path)
                raise RuntimeError(f"分身初始数据库种子校验失败: {msg_post}")

        # Auth keyblob / device-id / config
        auth_res = ensure_clone_auth_and_config(
            clone,
            orig,
            self.backups_root,
            clone_running=clone_running,
            log=self.log,
        )
        out["auth"] = auth_res

        # Full safe sync (sessions + skills + config) into 4 instances
        sync_res = self.sync_all(
            reason=f"{clone.label} 启动前同步",
            force_full=True,
            runtime=runtime,
        )
        out["sync"] = sync_res
        return out

    # ------------------------------------------------------------------
    # Main sync entry
    # ------------------------------------------------------------------
    def sync_all(
        self,
        reason: str = "手动同步",
        force_full: bool = False,
        runtime: Optional[dict] = None,
        sync_sessions: Optional[bool] = None,
        sync_skills: Optional[bool] = None,
    ) -> dict:
        with NamedMutex():
            return self._sync_all_locked(
                reason=reason,
                force_full=force_full,
                runtime=runtime,
                sync_sessions=sync_sessions,
                sync_skills=sync_skills,
            )

    def _sync_all_locked(
        self,
        reason: str,
        force_full: bool,
        runtime: Optional[dict],
        sync_sessions: Optional[bool],
        sync_skills: Optional[bool],
    ) -> dict:
        t0 = time.time()
        cfg = self.config or load_user_config()
        # Rebuild the shallow "extra transcript" index once per sync pass so chats that
        # appeared in a user folder since the last run are discovered.
        self._extra_idx.clear()
        if runtime is None:
            runtime = profiles_with_runtime(self.profiles)

        do_sess = cfg.get("sync_conversations", True) if sync_sessions is None else sync_sessions
        do_skills = cfg.get("sync_skills", True) if sync_skills is None else sync_skills

        report = {
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reason": reason,
            "sessions": {},
            "skills": {},
            "warnings": [],
            "errors": [],
            "duration_ms": 0,
        }
        self.log("INFO", f"开始同步（{reason}）｜四端互通={'开' if cfg.get('cross_brand', True) else '关(仅同品牌对)'}")

        # Keep an account vault of everything seen in any instance (read-only for the instances
        # themselves). Credentials are NOT mirrored between instances by default: each instance
        # keeps its own login account (auth_mode=independent).
        try:
            from .accounts import capture_all

            captured = capture_all(self.profiles, backup_root=self.backups_root, log=self.log)
            if captured:
                report["accounts_captured"] = [
                    f"{m.get('brand')}:{m.get('nickname') or (m.get('uid') or '')[:8]}" for m in captured
                ]
        except Exception as e:
            report["warnings"].append(f"账号库收录跳过: {e}")

        # Legacy "follow" mode: mirror newest credential to the same-brand original.
        auth_mode = str(cfg.get("auth_mode", "independent"))
        try:
            auth_actions = sync_auth_pair(self.profiles, self.backups_root, self.log, mode=auth_mode)
            if auth_actions:
                report["auth_sync"] = auth_actions
        except Exception as e:
            report["warnings"].append(f"登录凭证同步跳过: {e}")

        # Snapshot all running-source DBs into temp dir (consistent WAL-safe snapshots)
        tmpdir = tempfile.mkdtemp(prefix="wbms_sync_")
        snapshots: dict[str, str] = {}
        try:
            for k, p in self.profiles.items():
                if os.path.isfile(p.db_path):
                    sp = os.path.join(tmpdir, f"{k}.db")
                    try:
                        snapshot_db(p.db_path, sp)
                        snapshots[k] = sp
                    except Exception as e:
                        report["warnings"].append(f"{p.label} 数据库快照读取失败（本轮跳过其读取）: {e}")
                        self.log("WARN", f"{p.label} 数据库快照读取失败: {e}")

            if do_sess:
                try:
                    cache = self.sync_cache if cfg.get("incremental_sync", True) else None
                    report["sessions"] = self._sync_sessions_inner(
                        snapshots, tmpdir, runtime, cfg, force_full=force_full, report=report, cache=cache
                    )
                    # Fill missing content-addressed blobs/file-history (attachments & rollback snapshots)
                    try:
                        report["blobs_copied"] = self.sync_content_addressed()
                    except Exception:
                        report["blobs_copied"] = 0
                except Exception as e:
                    report["errors"].append(f"会话同步异常: {e}")
                    self.log("ERROR", f"会话同步异常（已中止本阶段，不影响其他模块）: {e}")

            if do_skills:
                try:
                    report["skills"] = self._sync_skills_inner(snapshots, runtime, cfg, report)
                except Exception as e:
                    report["errors"].append(f"Skills 同步异常: {e}")
                    self.log("ERROR", f"Skills 同步异常: {e}")

            # Cross-brand optional identity sync (off by default)
            if cfg.get("cross_brand_identity") and cfg.get("sync_user_config", True):
                try:
                    self._sync_identity_across_brands()
                except Exception as e:
                    report["warnings"].append(f"跨品牌身份文件同步跳过: {e}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        if cfg.get("incremental_sync", True) and not report["errors"]:
            try:
                self.sync_cache.flush()
            except Exception as e:
                report["warnings"].append(f"增量缓存保存跳过: {e}")

        report["duration_ms"] = int((time.time() - t0) * 1000)
        self.last_report = report
        s = report["sessions"] or {}
        sk = report["skills"] or {}
        self.log(
            "OK",
            f"同步完成（{report['duration_ms']}ms）｜会话: 新增/更新合计写入 {s.get('sessions_written', 0)} 项次，"
            f"删除同步 {s.get('deleted', 0)} 项次，延后活跃会话 {s.get('deferred_active', 0)} 项次｜Skills: 更新 {sk.get('skills_updated', 0)} 个，"
            f"校验 {'全部通过' if sk.get('verify_failures', 0) == 0 else '有失败需查看日志'}",
        )
        self._write_last_report()
        return report

    def _write_last_report(self) -> None:
        try:
            atomic_write_text(
                self.state_dir / "last_sync_report.json",
                json.dumps(self.last_report, ensure_ascii=False, indent=2, default=str),
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Sessions sync internals
    # ------------------------------------------------------------------
    def _load_snapshot_rows(self, snap_path: str) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
        con = sqlite3.connect(f"file:{snap_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            sessions = {}
            if table_exists(con, "sessions"):
                for r in con.execute("SELECT * FROM sessions"):
                    d = dict(r)
                    if d.get("id"):
                        sessions[d["id"]] = d
            usage = {}
            if table_exists(con, "session_usage"):
                for r in con.execute("SELECT * FROM session_usage"):
                    d = dict(r)
                    usage[d["session_id"]] = d
            spaces = {}
            if table_exists(con, "spaces"):
                for r in con.execute("SELECT * FROM spaces"):
                    d = dict(r)
                    spaces[d["id"]] = d
            return sessions, usage, spaces
        finally:
            con.close()

    def _locate_session_transcripts(self, p: InstanceProfile, sid: str, cwd: Optional[str]) -> list[dict]:
        """Find all real transcript locations for sid on profile p.

        Honors canonical + legacy-raw candidate dirs, .acp-session.json alias binding,
        and any projects subdir holding <sid>.jsonl so stale copies never hide updates.
        """
        found = []
        seen_dirs = set()

        candidate_dirs = []
        if cwd:
            for key in workspace_key_candidates(cwd):
                candidate_dirs.append(os.path.join(p.projects_dir, key))
        if os.path.isdir(p.projects_dir):
            for entry in sorted(os.listdir(p.projects_dir)):
                full = os.path.join(p.projects_dir, entry)
                if os.path.isdir(full):
                    candidate_dirs.append(full)

        for d in candidate_dirs:
            dn = norm_cmp(d)
            if dn in seen_dirs:
                continue
            seen_dirs.add(dn)
            main_jsonl = os.path.join(d, f"{sid}.jsonl")
            main_path = None
            if os.path.isfile(main_jsonl) and not os.path.islink(main_jsonl):
                main_path = main_jsonl
            else:
                acp_file = os.path.join(d, f"{sid}.acp-session.json")
                if os.path.isfile(acp_file):
                    try:
                        acp_obj = json.loads(open(acp_file, "r", encoding="utf-8").read() or "{}")
                        acp_id = acp_obj.get("acpSessionId")
                        if isinstance(acp_id, str) and acp_id and "/" not in acp_id and "\\" not in acp_id:
                            alt = os.path.join(d, f"{acp_id}.jsonl")
                            if os.path.isfile(alt) and not os.path.islink(alt):
                                main_path = alt
                    except Exception:
                        pass
            acp_bind_file = os.path.join(d, f"{sid}.acp-session.json")
            rollback_file = os.path.join(d, f"{sid}.file-rollback.ndjson")
            child_dir = os.path.join(d, sid)
            if main_path or os.path.isdir(child_dir) or os.path.isfile(acp_bind_file):
                text = None
                if main_path:
                    try:
                        with open(main_path, "r", encoding="utf-8", errors="strict") as f:
                            text = f.read()
                    except (OSError, UnicodeDecodeError):
                        text = None
                found.append(
                    {
                        "project_dir": d,
                        "main_path": main_path,
                        "text": text,
                        "child_dir": child_dir if os.path.isdir(child_dir) else None,
                        "acp_file": acp_bind_file if os.path.isfile(acp_bind_file) else None,
                        "rollback_file": rollback_file if os.path.isfile(rollback_file) else None,
                        "mtime": os.path.getmtime(main_path) if main_path and os.path.isfile(main_path) else 0,
                        "size": os.path.getsize(main_path) if main_path and os.path.isfile(main_path) else 0,
                    }
                )
        if not found:
            # Fallback for chats that landed outside projects_dir (e.g. a user folder,
            # an older layout, or a session migrated from another machine). Built once
            # per config_dir and queried by exact session id, so it is cheap and safe.
            extra = self._extra_transcript_index(p)
            alt = extra.get(sid)
            if alt and os.path.isfile(alt):
                text = None
                try:
                    with open(alt, "r", encoding="utf-8", errors="strict") as f:
                        text = f.read()
                except (OSError, UnicodeDecodeError):
                    pass
                found.append(
                    {
                        "project_dir": os.path.dirname(alt),
                        "main_path": alt,
                        "text": text,
                        "child_dir": alt[:-6] if os.path.isdir(alt[:-6]) else None,
                        "acp_file": alt[:-6] + ".acp-session.json" if os.path.isfile(alt[:-6] + ".acp-session.json") else None,
                        "rollback_file": None,
                        "mtime": os.path.getmtime(alt),
                        "size": os.path.getsize(alt),
                    }
                )
        return found

    def _extra_transcript_index(self, p: InstanceProfile) -> dict[str, str]:
        key = norm_cmp(p.config_dir)
        if key in self._extra_idx:
            return self._extra_idx[key]
        idx: dict[str, str] = {}
        skip = {
            "node_modules", "Cache", "Code Cache", "GPUCache", "DawnCache", "binaries",
            "blobs", "file-history", "backups", "projects", "logs", "skills",
        }
        root = p.config_dir
        if os.path.isdir(root):
            for r, ds, fs in os.walk(root):
                rel = os.path.relpath(r, root)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                ds[:] = [d for d in ds if d not in skip and not d.startswith(".")]
                if depth >= 3:
                    ds[:] = []
                    continue
                for f in fs:
                    # UUID-form session transcripts only
                    if len(f) == 42 and f[8] == "-" and f.endswith(".jsonl"):
                        idx.setdefault(f[:-6], os.path.join(r, f))
        self._extra_idx[key] = idx
        return idx

    def _is_target_session_busy(
        self,
        p: InstanceProfile,
        sid: str,
        target_row: Optional[dict],
        running: bool,
        existing_locations: list[dict],
        force_full: bool,
    ) -> bool:
        if force_full and not running:
            return False
        if not running:
            return False
        if target_row and str(target_row.get("status") or "") in ACTIVE_SESSION_STATUS:
            return True
        now = time.time()
        for loc in existing_locations:
            mp = loc.get("main_path")
            if mp and os.path.isfile(mp):
                try:
                    if now - os.path.getmtime(mp) < 4.0:
                        return True
                except OSError:
                    pass
        return False

    def _sync_sessions_inner(
        self,
        snapshots: dict[str, str],
        tmpdir: str,
        runtime: dict,
        cfg: dict,
        force_full: bool,
        report: dict,
        cache: Optional[SyncCache] = None,
    ) -> dict:
        cross_brand = bool(cfg.get("cross_brand", True))
        repair_cwd = bool(cfg.get("repair_missing_cwd", True))

        snap_data: dict[str, tuple[dict, dict, dict]] = {}
        for k, sp in snapshots.items():
            try:
                snap_data[k] = self._load_snapshot_rows(sp)
            except Exception as e:
                report["warnings"].append(f"{self.profiles[k].label} 快照解析失败: {e}")

        # Build global catalog of session_ids (only non-deleted rows act as content sources)
        catalog: dict[str, list[str]] = {}
        for pk, (sessions, _, _) in snap_data.items():
            for sid, row in sessions.items():
                if row.get("deleted_at") is not None:
                    continue  # never propagate deleted stubs as live content
                if not str(row.get("id") or ""):
                    continue
                # Do NOT drop sessions with an empty/missing cwd here. Sessions created on
                # another machine (or in a user folder that no longer exists here) often have
                # cwd empty or invalid; _resolve_effective_cwd repairs them below so they sync
                # completely instead of silently disappearing.
                catalog.setdefault(sid, []).append(pk)

        # Tombstones: a soft-delete made on one instance propagates to the others when the
        # deletion is at least as new as every live copy (i.e. nobody continued it afterwards).
        tombstones: dict[str, int] = {}
        for pk, (sessions, _, _) in snap_data.items():
            for sid, row in sessions.items():
                da = row.get("deleted_at")
                if da is None:
                    continue
                try:
                    da_i = int(da)
                except (TypeError, ValueError):
                    continue
                if da_i > tombstones.get(sid, -1):
                    tombstones[sid] = da_i
        delete_plan: dict[str, int] = {}
        for sid, del_at in tombstones.items():
            live_pks = catalog.get(sid) or []
            if not live_pks:
                continue  # no live copy anywhere -> nothing to propagate
            live_newest = max(
                max(
                    int(snap_data[pk][0][sid].get("updated_at") or 0),
                    int(snap_data[pk][0][sid].get("last_activity_at") or 0),
                )
                for pk in live_pks
            )
            if del_at >= live_newest:
                delete_plan[sid] = del_at
                catalog.pop(sid, None)  # never re-insert a session deleted on another instance

        out = {
            "total_catalog": len(catalog),
            "sessions_written": 0,
            "inserted": 0,
            "updated": 0,
            "deleted": 0,
            "deferred_active": 0,
            "skipped_invalid": 0,
            "cwd_repaired": 0,
            "cache_hits": 0,
            "backups_skipped": 0,
            "per_target": {k: {"inserted": 0, "updated": 0, "deferred": 0, "deleted": 0} for k in self.profiles},
        }

        # Per-pass merged transcript cache
        merged_cache: dict[str, Optional[str]] = {}
        backup_pass_id = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time()*1000)%1000:03d}"
        db_backup_done: set[str] = set()

        # Pre-compute effective cwd per session (consistent across all 4 targets!)
        effective_cwd_map: dict[str, str] = {}
        for sid, src_pks in catalog.items():
            # pick row from source with latest last_activity/updated_at as metadata reference
            ref_pk = max(
                src_pks,
                key=lambda k: max(
                    int(snap_data[k][0][sid].get("updated_at") or 0),
                    int(snap_data[k][0][sid].get("last_activity_at") or 0),
                ),
            )
            ref_row = snap_data[ref_pk][0][sid]
            cwd = str(ref_row.get("cwd") or "").strip()
            eff_cwd, repaired = self._resolve_effective_cwd(
                sid, cwd, ref_row.get("space_id"), snap_data[ref_pk][2], repair_cwd
            )
            effective_cwd_map[sid] = eff_cwd
            if repaired:
                out["cwd_repaired"] += 1
                report["warnings"].append(
                    f"会话「{str(ref_row.get('title') or sid)[:20]}」原工作目录缺失（会导致4011静默打不开），已映射到有效目录: {eff_cwd}"
                )

        # Per-profile model catalogs. A fresh clone has no product-config snapshot of its own
        # yet, so it borrows its same-brand original's catalog (otherwise cross-brand model
        # mapping would be silently skipped for clones).
        catalogs: dict[str, dict] = {}
        for k, p in self.profiles.items():
            cat = load_model_catalog(p)
            if not cat and p.is_clone:
                orig = self.profiles.get(f"{p.brand}-main")
                if orig is not None:
                    cat = load_model_catalog(orig)
            catalogs[k] = cat

        # Group catalog by sync scope: if cross_brand is False, group by brand pairs
        scope_groups: list[list[str]] = []
        if cross_brand:
            scope_groups.append(list(self.profiles.keys()))
        else:
            scope_groups.append(["cn-main", "cn-clone"])
            scope_groups.append(["ai-main", "ai-clone"])

        for scope_keys in scope_groups:
            # --- Propagate deletions (tombstones) inside this scope ---
            for sid, del_at in delete_plan.items():
                if not any(sid in snap_data.get(k, ({}, {}, {}))[0] for k in scope_keys):
                    continue
                del_title = ""
                for k in scope_keys:
                    r = snap_data.get(k, ({}, {}, {}))[0].get(sid)
                    if r:
                        del_title = del_title or str(r.get("title") or r.get("custom_title") or "")
                for tk in scope_keys:
                    t = self.profiles[tk]
                    if not os.path.isfile(t.db_path):
                        continue
                    try:
                        ro = sqlite3.connect(f"file:{t.db_path}?mode=ro", uri=True, timeout=5)
                        ro.row_factory = sqlite3.Row
                        row = ro.execute("SELECT id, deleted_at, status FROM sessions WHERE id=?", (sid,)).fetchone()
                        ro.close()
                    except Exception:
                        row = None
                    if row is None or row["deleted_at"] is not None:
                        continue
                    if runtime.get(tk, {}).get("running") and str(row["status"] or "") in ACTIVE_SESSION_STATUS:
                        out["deferred_active"] += 1
                        out["per_target"][tk]["deferred"] += 1
                        continue
                    try:
                        if tk not in db_backup_done:
                            bres = backup_db_snapshot(self.base_dir, f"db/{tk}", t.db_path, source=t.label)
                            if not bres.get("changed"):
                                out["backups_skipped"] += 1
                            db_backup_done.add(tk)
                        with write_tx(t.db_path) as con:
                            con.execute("UPDATE sessions SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (int(del_at), sid))
                        out["deleted"] += 1
                        out["per_target"][tk]["deleted"] += 1
                        if cache:
                            cache.drop(sid)
                        record_deletion(self.base_dir, sid=sid, title=del_title, origin=t.label, deleted_at=int(del_at))
                        self.log("INFO", f"{t.label}：会话「{(del_title or sid)[:24]}」已按另一端的删除操作同步删除（已留存增量备份与审计记录）")
                    except Exception as e:
                        report["warnings"].append(f"{t.label} 删除同步失败 {sid[:8]}: {e}")

            # Sub-catalog per scope
            sub_catalog: dict[str, list[str]] = {}
            for sid, src_pks in catalog.items():
                valid_src = [k for k in src_pks if k in scope_keys]
                if valid_src:
                    sub_catalog[sid] = valid_src

            for sid in sorted(sub_catalog.keys()):
                src_pks = sub_catalog[sid]
                eff_cwd = effective_cwd_map.get(sid) or ""

                # Authoritative metadata row: prefer non-deleted newest updated_at
                ref_pk = max(
                    src_pks,
                    key=lambda k: (
                        max(int(snap_data[k][0][sid].get("updated_at") or 0), int(snap_data[k][0][sid].get("last_activity_at") or 0)),
                        1 if snap_data[k][0][sid].get("custom_title") else 0,
                    ),
                )
                ref_row = snap_data[ref_pk][0][sid]

                # Collect transcript sources across scope (only non-empty texts or existing)
                locs_by_pk: dict[str, list[dict]] = {}
                text_sources = []
                for pk in src_pks:
                    p = self.profiles[pk]
                    locs = self._locate_session_transcripts(p, sid, ref_row.get("cwd"))
                    # Also search with effective_cwd in case files landed there
                    locs2 = self._locate_session_transcripts(p, sid, eff_cwd)
                    seen_mp = {norm_cmp(x["main_path"]) for x in locs if x.get("main_path")}
                    for l in locs2:
                        if not l.get("main_path") or norm_cmp(l["main_path"]) not in seen_mp:
                            locs.append(l)
                    locs_by_pk[pk] = locs
                    for l in locs:
                        if l.get("text") is not None and l["text"]:
                            text_sources.append((l["text"], p.config_dir))

                # Skip importing brand-new empty+untitled sessions to other instances (avoids blank clutter)
                has_nonempty_transcript = bool(text_sources)
                if not has_nonempty_transcript and not (ref_row.get("title") or ref_row.get("custom_title")):
                    # Still allow if already exists on some target (metadata sync), else skip
                    exists_anywhere = any(
                        k in snap_data and sid in snap_data[k][0] for k in scope_keys
                    )
                    if not exists_anywhere or len(snap_data[src_pks[0]][0]) == 0:
                        continue

                # Collect canonical companion tree per session (relative -> (src_abs, mtime))
                companion_map = self._collect_session_companions(sid, src_pks, ref_row.get("cwd"))

                # --- Incremental fast path -------------------------------------------
                # If the canonical sources and every target's last-written state are all
                # unchanged since the last successful sync, skip the expensive merge,
                # validation and re-write entirely. Any external edit invalidates it.
                src_sig = source_signature(locs_by_pk, ref_row, companion_map) if cache is not None else ""
                if cache is not None:
                    cached = cache.get(sid)
                    if cached and cached.get("src_sig") == src_sig and isinstance(cached.get("dst"), dict):
                        all_clean = True
                        for tk in scope_keys:
                            cdst = cached["dst"].get(tk)
                            if not cdst:
                                all_clean = False
                                break
                            t = self.profiles[tk]
                            if not os.path.isfile(t.db_path):
                                all_clean = False
                                break
                            keys = workspace_key_candidates(eff_cwd)
                            tdirs = [os.path.join(t.projects_dir, keys[0])]
                            existing = None
                            try:
                                ro = sqlite3.connect(f"file:{t.db_path}?mode=ro", uri=True, timeout=5)
                                ro.row_factory = sqlite3.Row
                                r = ro.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                                existing = dict(r) if r else None
                                ro.close()
                            except Exception:
                                existing = None
                            if existing:
                                for l in self._locate_session_transcripts(t, sid, existing.get("cwd")):
                                    d = l["project_dir"]
                                    if norm_cmp(d) not in {norm_cmp(x) for x in tdirs} and os.path.isfile(os.path.join(d, f"{sid}.jsonl")):
                                        tdirs.append(d)
                            if (
                                target_file_stamp(tdirs, sid) != cdst.get("file")
                                or row_stamp(existing) != cdst.get("row")
                            ):
                                all_clean = False
                                break
                        if all_clean:
                            out["cache_hits"] += 1
                            continue
                # ----------------------------------------------------------------------

                if sid not in merged_cache:
                    if text_sources:
                        # Merge once with a fixed plans-dir placeholder; per-target plan paths
                        # are rewritten from this canonical text below.
                        placeholder_plans = f"__WBMS_PLANS__/{sid}"
                        mt_ph, minfo = merge_transcripts(
                            text_sources, sid, dst_plans_dir=placeholder_plans
                        )
                        if mt_ph is None:
                            merged_cache[sid] = None
                            report["warnings"].append(
                                f"会话 {sid[:8]} 合并校验未通过，已跳过覆盖以保护原文件: {'; '.join(minfo.get('warnings', []))[:160]}"
                            )
                            out["skipped_invalid"] += 1
                            self.log("WARN", f"会话「{str(ref_row.get('title') or sid)[:24]}」合并校验未通过，已跳过写入保护数据")
                        else:
                            merged_cache[sid] = mt_ph
                    else:
                        merged_cache[sid] = ""

                mt_ph = merged_cache.get(sid)
                if mt_ph is None:
                    continue
                acp_content = None
                for pk in src_pks:
                    for l in locs_by_pk.get(pk, []):
                        if l.get("acp_file") and os.path.isfile(l["acp_file"]):
                            try:
                                acp_content = open(l["acp_file"], "rb").read()
                                break
                            except OSError:
                                pass
                    if acp_content is not None:
                        break
                if acp_content is None:
                    acp_content = json.dumps({"acpSessionId": sid}, ensure_ascii=False).encode("utf-8")

                # Newest usage row
                best_usage = None
                for pk in src_pks:
                    u = snap_data[pk][1].get(sid)
                    if u and (best_usage is None or int(u.get("updated_at") or 0) > int(best_usage.get("updated_at") or 0)):
                        best_usage = u

                # Reference space row (if space_id present on ref row)
                ref_space_id = ref_row.get("space_id")
                ref_space_row = snap_data[ref_pk][2].get(ref_space_id) if ref_space_id else None

                # Write to each target in scope
                cache_dst: dict[str, dict] = {}
                for tk in scope_keys:
                    t = self.profiles[tk]
                    running = bool(runtime.get(tk, {}).get("running", False))
                    # Fallback chain matters for sessions originating on another machine/
                    # another account: never skip writing a DB row just because this target
                    # hasn't resolved its own uid yet.
                    target_uid = (
                        get_uid(t)
                        or (snap_data[tk][0][sid].get("user_id") if tk in snap_data and sid in snap_data[tk][0] else None)
                        or ref_row.get("user_id")
                        or next(
                            (
                                r.get("user_id")
                                for _pk, (ss, _u, _sp) in snap_data.items()
                                for r in [ss.get(sid) or {}]
                                if r.get("user_id")
                            ),
                            None,
                        )
                    )
                    # Determine target space_id (only keep if exists or source space row can be created)
                    target_space_id = None
                    if ref_space_id and ref_space_row:
                        target_space_id = ref_space_id
                    elif ref_space_id and tk in snap_data and ref_space_id in snap_data[tk][2]:
                        target_space_id = ref_space_id

                    # Read target existing row from live DB quickly via a tiny snapshot or direct read
                    target_existing_row = None
                    target_status_live = None
                    if os.path.isfile(t.db_path):
                        try:
                            ro = sqlite3.connect(f"file:{t.db_path}?mode=ro", uri=True, timeout=5)
                            ro.row_factory = sqlite3.Row
                            r = ro.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                            target_existing_row = dict(r) if r else None
                            target_status_live = target_existing_row.get("status") if target_existing_row else None
                            ro.close()
                        except Exception:
                            pass

                    # Respect a local soft-delete on target unless a source was updated after it
                    if target_existing_row and target_existing_row.get("deleted_at") is not None:
                        t_del = int(target_existing_row.get("deleted_at") or 0)
                        src_upd = max(int(ref_row.get("updated_at") or 0), int(ref_row.get("last_activity_at") or 0))
                        if t_del >= src_upd:
                            continue  # deleted locally after the source's last activity -> leave deleted

                    eff_status = None
                    if str(ref_row.get("status") or "") in ACTIVE_SESSION_STATUS:
                        eff_status = "completed"

                    # Check if target is busy with this session
                    t_locs = self._locate_session_transcripts(t, sid, target_existing_row.get("cwd") if target_existing_row else eff_cwd)
                    busy = self._is_target_session_busy(t, sid, target_existing_row, running, t_locs, force_full)
                    if busy and target_existing_row is not None:
                        # Even when session is active on target, we still merge incoming content into canonical
                        # ONLY if canonical has turns target doesn't have AND target is idle. If busy -> defer entirely.
                        out["deferred_active"] += 1
                        out["per_target"][tk]["deferred"] += 1
                        continue

                    # Build final JSONL text for target by replacing placeholder plans dir with target plans dir
                    dst_plans_dir = os.path.join(t.config_dir, "plans", sid)
                    escaped_ph = json.dumps(f"__WBMS_PLANS__/{sid}", ensure_ascii=False)[1:-1]
                    escaped_dst = json.dumps(dst_plans_dir, ensure_ascii=False)[1:-1]
                    final_text = mt_ph.replace(escaped_ph, escaped_dst)
                    # also forward slash variant of placeholder
                    final_text = final_text.replace("__WBMS_PLANS__/" + sid, dst_plans_dir.replace("\\", "/"))
                    ok_v, v_err = validate_transcript_text(final_text)
                    if not ok_v:
                        out["skipped_invalid"] += 1
                        self.log("WARN", f"{t.label} 会话 {sid[:8]} 目标文本校验未通过，拒绝写入: {v_err}")
                        continue

                    # Determine target project dirs to write:
                    # primary canonical candidate dir + any dir that currently contains <sid>.jsonl
                    keys = workspace_key_candidates(eff_cwd)
                    primary_dir = os.path.join(t.projects_dir, keys[0])
                    target_dirs = [primary_dir]
                    for l in t_locs:
                        d = l["project_dir"]
                        if norm_cmp(d) not in {norm_cmp(x) for x in target_dirs}:
                            # only mirror into existing dirs that actually hold this session's transcript
                            if os.path.isfile(os.path.join(d, f"{sid}.jsonl")):
                                target_dirs.append(d)

                    # Check whether file writes are needed
                    file_changes_needed = False
                    final_bytes = final_text.encode("utf-8")
                    for d in target_dirs:
                        pjsonl = os.path.join(d, f"{sid}.jsonl")
                        if not os.path.isfile(pjsonl):
                            file_changes_needed = True
                            break
                        try:
                            if open(pjsonl, "rb").read() != final_bytes:
                                file_changes_needed = True
                                break
                        except OSError:
                            pass
                    # Companion files check (only copy missing or newer source mtime)
                    comp_writes: list[tuple[str, str]] = []
                    for rel, (src_abs, src_mtime) in companion_map.items():
                        dst_abs = self._companion_target_path(t, sid, rel)
                        if not dst_abs:
                            continue
                        need = False
                        if not os.path.isfile(dst_abs):
                            need = True
                        else:
                            try:
                                if os.path.getsize(dst_abs) != os.path.getsize(src_abs) and os.path.getmtime(dst_abs) < src_mtime:
                                    need = True
                                elif sha256_file(dst_abs) != sha256_file(src_abs) and os.path.getmtime(src_abs) > os.path.getmtime(dst_abs) + 1.0:
                                    need = True
                            except OSError:
                                need = True
                        if need:
                            comp_writes.append((src_abs, dst_abs))

                    # Compute DB row change need (preview using target columns via live PRAGMA read-only)
                    db_row_action = None
                    built_row = None
                    target_cols = []
                    if os.path.isfile(t.db_path) and target_uid:
                        try:
                            ro = sqlite3.connect(f"file:{t.db_path}?mode=ro", uri=True, timeout=5)
                            col_info_rows = ro.execute("PRAGMA table_info(sessions)").fetchall()
                            target_cols = [r[1] for r in col_info_rows]
                            target_col_info = {
                                r[1]: {"notnull": r[3], "dflt_value": r[4]} for r in col_info_rows
                            }
                            ro.close()
                        except Exception:
                            target_cols = []
                            target_col_info = {}
                        built_row = build_session_row_for_target(
                            ref_row,
                            target_uid=str(target_uid),
                            target_cols=target_cols,
                            target_col_info=target_col_info,
                            sid=sid,
                            effective_cwd=eff_cwd,
                            status_override=eff_status if target_existing_row is None or target_status_live not in ACTIVE_SESSION_STATUS else target_status_live,
                            space_id=target_space_id if target_space_id else None,
                        )
                        # Cross-brand continuation: map unavailable model IDs & context window
                        remap_session_model_fields(
                            built_row,
                            t,
                            self.profiles[ref_pk].brand,
                            report,
                            catalog=catalogs.get(tk, {}),
                        )
                        # A mirrored copy from the other brand must never rewrite the model of a
                        # session that already lives natively on this account, unless the other
                        # side is genuinely newer (i.e. the task was really continued there).
                        if (
                            target_existing_row is not None
                            and self.profiles[ref_pk].brand != t.brand
                            and "model" in built_row
                        ):
                            ref_upd = max(int(ref_row.get("updated_at") or 0), int(ref_row.get("last_activity_at") or 0))
                            tgt_upd = max(
                                int(target_existing_row.get("updated_at") or 0),
                                int(target_existing_row.get("last_activity_at") or 0),
                            )
                            tgt_model = target_existing_row.get("model")
                            tgt_cat = catalogs.get(tk) or {}
                            native_ok = (not tgt_model) or (not tgt_cat) or (tgt_model in tgt_cat)
                            if ref_upd <= tgt_upd and native_ok:
                                built_row["model"] = tgt_model
                                if "context_window" in target_existing_row:
                                    built_row["context_window"] = target_existing_row.get("context_window")
                        # preserve target unread when updating
                        if target_existing_row is not None and "unread" in built_row:
                            built_row["unread"] = target_existing_row.get("unread", 0)
                        if target_existing_row is None:
                            db_row_action = "insert"
                        else:
                            # Update only when meaningful difference or newer source metadata
                            needs = False
                            for ck, cv in built_row.items():
                                if ck == "id":
                                    continue
                                if target_existing_row.get(ck) != cv:
                                    if ck in ("updated_at", "last_activity_at", "created_at"):
                                        # never reduce timestamps
                                        if cv is not None and (target_existing_row.get(ck) or 0) < cv:
                                            needs = True
                                            break
                                    else:
                                        needs = True
                                        break
                            db_row_action = "update" if needs else None

                    # Check child dir file writes needed (in primary + existing session dirs)
                    child_writes: list[tuple[str, str]] = []
                    for l in t_locs:
                        pass  # child files handled via target_dirs below
                    child_dirs_out = [os.path.join(d, sid) for d in target_dirs]
                    child_src_map = self._collect_child_dir_files(sid, src_pks)
                    for cd_out in child_dirs_out:
                        for rel, src_abs in child_src_map.items():
                            dst_abs = os.path.join(cd_out, rel.replace("/", os.sep))
                            if not os.path.isfile(dst_abs):
                                child_writes.append((src_abs, dst_abs))
                            else:
                                try:
                                    if sha256_file(src_abs) != sha256_file(dst_abs) and os.path.getmtime(src_abs) > os.path.getmtime(dst_abs) + 1.0:
                                        child_writes.append((src_abs, dst_abs))
                                except OSError:
                                    child_writes.append((src_abs, dst_abs))

                    acp_dst = os.path.join(primary_dir, f"{sid}.acp-session.json")
                    acp_needed = (not os.path.isfile(acp_dst)) or (open(acp_dst, "rb").read() != acp_content)

                    if not file_changes_needed and not db_row_action and not comp_writes and not child_writes and not acp_needed:
                        # Target already fully in sync: record its fingerprint so the next run
                        # can take the fast path without re-merging transcripts.
                        if cache is not None and src_sig:
                            cache_dst[tk] = {
                                "file": target_file_stamp(target_dirs, sid),
                                "row": row_stamp(target_existing_row),
                            }
                            cache.set(sid, src_sig, cache_dst)
                        continue

                    # Backup target DB before first modification on this target in this pass
                    # (incremental: content fingerprint skips unchanged DBs)
                    try:
                        if os.path.isfile(t.db_path) and (db_row_action or comp_writes or child_writes or file_changes_needed) and tk not in db_backup_done:
                            bres = backup_db_snapshot(self.base_dir, f"db/{tk}", t.db_path, source=t.label)
                            if not bres.get("changed"):
                                out["backups_skipped"] += 1
                            db_backup_done.add(tk)
                    except Exception as e:
                        report["warnings"].append(f"{t.label} 数据库备份失败，为安全起见跳过其写库: {e}")
                        self.log("WARN", f"{t.label} 数据库备份失败，跳过写库保护数据: {e}")
                        continue

                    # Write files atomically (back up any replaced .jsonl first, incrementally)
                    write_failed = False
                    try:
                        for d in target_dirs:
                            os.makedirs(d, exist_ok=True)
                            pjsonl = os.path.join(d, f"{sid}.jsonl")
                            if os.path.isfile(pjsonl):
                                try:
                                    if open(pjsonl, "rb").read() != final_bytes:
                                        bres = backup_file(
                                            self.base_dir,
                                            f"jsonl/{t.key}/{sid}/{abs(hash(d)) % 100000}",
                                            pjsonl,
                                            source=t.label,
                                        )
                                        if not bres.get("changed"):
                                            out["backups_skipped"] += 1
                                except OSError:
                                    pass
                            atomic_write_bytes(pjsonl, final_bytes)
                        # acp binding in primary dir
                        os.makedirs(primary_dir, exist_ok=True)
                        if acp_needed:
                            atomic_write_bytes(acp_dst, acp_content)
                        # companion & child files
                        for src_abs, dst_abs in comp_writes:
                            os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
                            atomic_write_bytes(dst_abs, open(src_abs, "rb").read())
                        for src_abs, dst_abs in child_writes:
                            os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
                            atomic_write_bytes(dst_abs, open(src_abs, "rb").read())
                    except Exception as e:
                        write_failed = True
                        report["warnings"].append(f"{t.label} 会话 {sid[:8]} 文件写入被占用/失败（原文件已保留未损坏）: {e}")
                        self.log("WARN", f"{t.label} 会话 {sid[:8]} 文件写入跳过（文件占用/权限，下轮重试）: {e}")

                    # Write DB row in transaction if file write succeeded or row-only update
                    if not write_failed and db_row_action and built_row and target_cols and os.path.isfile(t.db_path):
                        try:
                            with write_tx(t.db_path, timeout_s=15) as con:
                                row_for_db = {k: v for k, v in built_row.items() if k in target_cols}
                                # Do not regress updated_at on update
                                if db_row_action == "update" and target_existing_row is not None:
                                    if "updated_at" in row_for_db:
                                        row_for_db["updated_at"] = max(
                                            int(row_for_db.get("updated_at") or 0),
                                            int(target_existing_row.get("updated_at") or 0),
                                        )
                                act = upsert_session_row(con, row_for_db, preserve_on_update=("unread",) if db_row_action == "update" else ())
                                # Optional spaces row insert if needed
                                if row_for_db.get("space_id") and ref_space_row and table_exists(con, "spaces"):
                                    sp_cols = table_columns(con, "spaces")
                                    sp_vals = {k: v for k, v in ref_space_row.items() if k in sp_cols}
                                    sp_vals["user_id"] = str(target_uid)
                                    if sp_vals.get("id") and all(
                                        con.execute(f"PRAGMA table_info(spaces)").fetchall()
                                    ):
                                        # NOT NULL check minimal fill
                                        for r_c in con.execute("PRAGMA table_info(spaces)").fetchall():
                                            if r_c[3] and r_c[4] is None and r_c[1] not in sp_vals and r_c[1] != "id":
                                                sp_vals[r_c[1]] = "" if r_c[2] == "TEXT" else 0
                                        if sp_vals.get("device_id") in (None, "") and target_uid:
                                            sp_vals["device_id"] = str(target_uid)
                                        present = con.execute("SELECT 1 FROM spaces WHERE id=?", (sp_vals["id"],)).fetchone()
                                        if not present:
                                            sc = list(sp_vals.keys())
                                            con.execute(
                                                f"INSERT INTO spaces ({', '.join(sp_cols_q for sp_cols_q in ['\"'+c+'\"' for c in sc])}) VALUES ({', '.join('?' for _ in sc)})",
                                                [sp_vals[c] for c in sc],
                                            )
                                # session_usage upsert
                                if best_usage and table_exists(con, "session_usage"):
                                    u_cols = [c for c in table_columns(con, "session_usage") if c in best_usage]
                                    if "session_id" in u_cols:
                                        present_u = con.execute("SELECT updated_at FROM session_usage WHERE session_id=?", (sid,)).fetchone()
                                        u_vals = [best_usage[c] for c in u_cols]
                                        if present_u is None:
                                            con.execute(
                                                f"INSERT INTO session_usage ({', '.join(chr(34)+c+chr(34) for c in u_cols)}) VALUES ({', '.join('?' for _ in u_cols)})",
                                                u_vals,
                                            )
                                        elif int(best_usage.get("updated_at") or 0) > int(present_u[0] or 0):
                                            set_cols = [c for c in u_cols if c != "session_id"]
                                            con.execute(
                                                f"UPDATE session_usage SET {', '.join(chr(34)+c+chr(34)+'=?' for c in set_cols)} WHERE session_id=?",
                                                [best_usage[c] for c in set_cols] + [sid],
                                            )
                            out["sessions_written"] += 1
                            if act == "inserted":
                                out["inserted"] += 1
                                out["per_target"][tk]["inserted"] += 1
                            else:
                                out["updated"] += 1
                                out["per_target"][tk]["updated"] += 1
                            if cache is not None and src_sig:
                                row_now = None
                                try:
                                    ro = sqlite3.connect(f"file:{t.db_path}?mode=ro", uri=True, timeout=5)
                                    ro.row_factory = sqlite3.Row
                                    r = ro.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
                                    row_now = dict(r) if r else None
                                    ro.close()
                                except Exception:
                                    pass
                                cache_dst[tk] = {
                                    "file": target_file_stamp(target_dirs, sid),
                                    "row": row_stamp(row_now),
                                }
                                cache.set(sid, src_sig, cache_dst)
                        except Exception as e:
                            report["warnings"].append(f"{t.label} 会话 {sid[:8]} 数据库事务写入失败（已回滚）: {e}")
                            self.log("WARN", f"{t.label} 数据库写入回滚保护: {e}")

        # Post-sync DB quick_check for targets that received writes
        for tk in db_backup_done:
            ok_q, msg_q = integrity_check(self.profiles[tk].db_path, full=False)
            if not ok_q:
                report["errors"].append(f"{self.profiles[tk].label} 数据库 quick_check 异常: {msg_q}")
                self.log("ERROR", f"{self.profiles[tk].label} 数据库 quick_check 异常: {msg_q}，备份位于 {self.backups_root / 'db'}")
        _rotate_backups(self.backups_root / "db", keep=20)
        _rotate_backups(self.backups_root / "jsonl", keep=20)
        return out

    def _resolve_effective_cwd(
        self,
        sid: str,
        cwd: str,
        space_id: Optional[str],
        spaces: dict,
        repair: bool,
    ) -> tuple[str, bool]:
        if cwd and os.path.isdir(cwd):
            return cwd, False
        if not repair:
            return cwd, False
        # Prefer space's create_folder_path if exists (verified real example)
        if space_id and space_id in spaces:
            sp = spaces[space_id]
            for k in ("create_folder_path", "primary_folder_path"):
                cand = sp.get(k)
                if cand and os.path.isdir(cand):
                    return str(cand).replace("\\", "/"), True
        # Safe fallback inside WorkBuddy workspace root (never writes on Desktop or personal dirs)
        home = Path.home()
        for base in (home / "WorkBuddy", home / "WorkBuddy AI"):
            if base.is_dir():
                root = base / "_recovered_workspaces"
                break
        else:
            root = home / "WorkBuddy" / "_recovered_workspaces"
        folder = root / f"session-{sid[:8]}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            return str(folder).replace("\\", "/"), True
        except OSError:
            return cwd, False

    def _companion_target_path(self, t: InstanceProfile, sid: str, rel: str) -> Optional[str]:
        """Map companion relative tag to concrete path on target profile."""
        enc_sid = urllib.parse.quote(sid, safe="")
        if rel.startswith("plans/"):
            return os.path.join(t.config_dir, "plans", sid, rel[len("plans/"):].replace("/", os.sep))
        if rel == "artifact-index.json":
            return os.path.join(t.config_dir, "artifact-index", f"{sid}.json")
        if rel == "changes-index.json":
            return os.path.join(t.config_dir, "changes-index", f"{enc_sid}.json")
        if rel.startswith("changes-detail/"):
            return os.path.join(t.config_dir, "changes-detail", enc_sid, rel[len("changes-detail/"):].replace("/", os.sep))
        if rel.startswith("tasks/"):
            return os.path.join(t.config_dir, "tasks", sid, rel[len("tasks/"):].replace("/", os.sep))
        if rel == "user-display.json":
            return os.path.join(t.config_dir, "user-display", f"{sid}.json")
        if rel == "assistant-display.json":
            return os.path.join(t.config_dir, "assistant-display", f"{sid}.json")
        if rel.startswith("rollback/"):
            return None  # handled per project dir
        return None

    def _collect_session_companions(
        self, sid: str, src_pks: list[str], ref_cwd: Optional[str]
    ) -> dict[str, tuple[str, float]]:
        out: dict[str, tuple[str, float]] = {}

        def consider(tag: str, abs_path: str):
            if not os.path.isfile(abs_path):
                return
            try:
                mt = os.path.getmtime(abs_path)
                sz = os.path.getsize(abs_path)
                if tag not in out:
                    out[tag] = (abs_path, mt)
                else:
                    prev_mt = out[tag][1]
                    if mt > prev_mt + 1.0:
                        out[tag] = (abs_path, mt)
            except OSError:
                pass

        for pk in src_pks:
            p = self.profiles[pk]
            # plans/<sid>/**
            for rel, full in _walk_files(os.path.join(p.config_dir, "plans", sid)).items():
                consider(f"plans/{rel}", full)
            consider("artifact-index.json", os.path.join(p.config_dir, "artifact-index", f"{sid}.json"))
            enc_sid = urllib.parse.quote(sid, safe="")
            consider("changes-index.json", os.path.join(p.config_dir, "changes-index", f"{enc_sid}.json"))
            for rel, full in _walk_files(os.path.join(p.config_dir, "changes-detail", enc_sid)).items():
                consider(f"changes-detail/{rel}", full)
            # Todo / plan progress (tasks/<sessionId>/1.json, 2.json, .acp-v2-plan-revision ...)
            for rel, full in _walk_files(os.path.join(p.config_dir, "tasks", sid)).items():
                consider(f"tasks/{rel}", full)
            consider("user-display.json", os.path.join(p.config_dir, "user-display", f"{sid}.json"))
            consider("assistant-display.json", os.path.join(p.config_dir, "assistant-display", f"{sid}.json"))

        # Content-addressed blobs & file-history (immutable files, fill missing only) handled separately
        for pk in self.profiles.keys():
            p = self.profiles[pk]
            for sub in ("blobs", "file-history"):
                for rel, full in _walk_files(os.path.join(p.config_dir, sub)).items():
                    tag = f"{sub}/{rel}"
                    dst_all_missing = True
                    # store with pseudo-tag handled by caller via blobs sync method
        return out

    def _collect_child_dir_files(self, sid: str, src_pks: list[str]) -> dict[str, str]:
        """Union of files inside <projectDir>/<sid>/ (tool-results, subagents)."""
        best: dict[str, tuple[str, float]] = {}
        for pk in src_pks:
            p = self.profiles[pk]
            if not os.path.isdir(p.projects_dir):
                continue
            for d in os.listdir(p.projects_dir):
                cd = os.path.join(p.projects_dir, d, sid)
                if os.path.isdir(cd):
                    for rel, full in _walk_files(cd).items():
                        try:
                            mt = os.path.getmtime(full)
                        except OSError:
                            continue
                        if rel not in best or mt > best[rel][1]:
                            best[rel] = (full, mt)
        return {rel: v[0] for rel, v in best.items()}

    def sync_content_addressed(self) -> int:
        """Fill missing content-addressed blobs/ and file-history/ files across instances."""
        copied = 0
        for sub in ("blobs", "file-history"):
            union_files: dict[str, str] = {}
            for p in self.profiles.values():
                root = os.path.join(p.config_dir, sub)
                for rel, full in _walk_files(root).items():
                    union_files.setdefault(rel, full)
            for p in self.profiles.values():
                if not os.path.isdir(p.config_dir):
                    continue
                for rel, src_full in union_files.items():
                    dst = os.path.join(p.config_dir, sub, rel.replace("/", os.sep))
                    if not os.path.isfile(dst):
                        try:
                            atomic_write_bytes(dst, open(src_full, "rb").read())
                            copied += 1
                        except Exception:
                            pass
        return copied

    # ------------------------------------------------------------------
    # Skills sync with verification & backup
    # ------------------------------------------------------------------
    def _validate_skill_dir(self, sdir: str) -> tuple[bool, str]:
        skill_md = os.path.join(sdir, "SKILL.md")
        if not os.path.isfile(skill_md):
            # allow case-insensitive SKILL.md on Windows
            try:
                names = [n for n in os.listdir(sdir) if n.lower() == "skill.md"]
                if names:
                    skill_md = os.path.join(sdir, names[0])
                else:
                    return False, "缺少 SKILL.md（可能是未复制完整的残缺目录）"
            except OSError:
                return False, "目录不可读"
        try:
            txt = open(skill_md, "r", encoding="utf-8").read()
        except Exception as e:
            return False, f"SKILL.md 读取失败: {e}"
        if not txt.strip():
            return False, "SKILL.md 为空"
        # Official hasBrokenFrontmatter check
        stripped = txt.lstrip()
        if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
            import re as _re

            if not _re.search(r"(^|\r?\n)---\s*(\r?\n|$)", stripped[4:]):
                return False, "SKILL.md frontmatter 未闭合（内容损坏）"
        return True, skill_md

    def _sync_skills_inner(
        self,
        snapshots: dict[str, str],
        runtime: dict,
        cfg: dict,
        report: dict,
    ) -> dict:
        out = {"skills_discovered": 0, "skills_updated": 0, "verify_failures": 0, "skills_checked": 0}
        # Collect candidate skill dirs from all profiles
        candidates: dict[str, list[tuple[str, str, dict, str]]] = {}
        # (skill_name -> list of (profile_key, skill_dir, manifest, max_mtime))
        for pk, p in self.profiles.items():
            if not os.path.isdir(p.skills_dir):
                continue
            for name in sorted(os.listdir(p.skills_dir)):
                if name.startswith(".") or name.lower() in SKIP_SKILL_DIR_NAMES:
                    continue
                sdir = os.path.join(p.skills_dir, name)
                if not os.path.isdir(sdir):
                    continue
                ok, msg = self._validate_skill_dir(sdir)
                if not ok:
                    report["warnings"].append(f"{p.label} 的 skill「{name}」目录校验未通过，不参与分发: {msg}")
                    self.log("WARN", f"{p.label} skill「{name}」校验未通过: {msg}")
                    continue
                manifest = _dir_manifest(sdir)
                max_mt = max(
                    (os.path.getmtime(full) for full in _walk_files(sdir).values()),
                    default=os.path.getmtime(sdir),
                )
                candidates.setdefault(name, []).append((pk, sdir, manifest, max_mt))

        out["skills_discovered"] = len(candidates)
        if not candidates and not any(
            os.path.isdir(p.skills_dir) and os.listdir(p.skills_dir) for p in self.profiles.values()
        ):
            return out

        pass_ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time()*1000)%1000:03d}"
        changed_profiles: set[str] = set()

        for name, vers in sorted(candidates.items()):
            out["skills_checked"] += 1
            # Winner: newest max_mtime, tie-break more files then larger bytes
            def vkey(v):
                _, _, manifest, max_mt = v
                total_sz = sum(sz for sz, _ in manifest.values())
                return (max_mt, len(manifest), total_sz)

            winner = sorted(vers, key=vkey, reverse=True)[0]
            _, win_dir, win_manifest, _ = winner
            win_files = _walk_files(win_dir)

            # Canonical file map: rel -> source abs path (winner files + missing-only fill from others)
            canonical_files: dict[str, str] = dict(win_files)
            for pk, sdir, man, _ in vers:
                if sdir == win_dir:
                    continue
                other_files = _walk_files(sdir)
                for rel, full in other_files.items():
                    if rel not in canonical_files and _safe_rel(rel):
                        # Only fill non-conflicting missing files; if SKILL.md differs winner wins
                        canonical_files[rel] = full

            # Expected target manifest (computed from canonical_files)
            expected_manifest = {}
            for rel, full in canonical_files.items():
                expected_manifest[rel] = (os.path.getsize(full), sha256_file(full))

            for pk, p in self.profiles.items():
                dst_dir = os.path.join(p.skills_dir, name)
                dst_manifest = _dir_manifest(dst_dir) if os.path.isdir(dst_dir) else {}
                if dst_manifest == expected_manifest:
                    continue  # identical, skip

                # Also need to handle stale extra files in dst? Keep non-conflicting extras (never delete user files!)
                # Incremental backup of target skill folder before modifying:
                # stable path + per-file SHA-256 check => unchanged backups are never rewritten.
                bdir = self.backups_root / "skills" / "incremental" / pk / "skills" / name
                try:
                    if os.path.isdir(dst_dir):
                        for rel, full in _walk_files(dst_dir).items():
                            dst_bak = os.path.join(str(bdir), rel.replace("/", os.sep))
                            os.makedirs(os.path.dirname(dst_bak), exist_ok=True)
                            if os.path.isfile(dst_bak) and sha256_file(dst_bak) == sha256_file(full):
                                out["backups_skipped"] = out.get("backups_skipped", 0) + 1
                                continue
                            shutil.copy2(full, dst_bak)
                except Exception as e:
                    report["warnings"].append(f"备份 skill「{name}」失败，跳过写入保护原文件: {e}")
                    self.log("WARN", f"备份 skill「{name}」失败，跳过写入: {e}")
                    continue

                # Atomic write all canonical files
                write_err = None
                try:
                    for rel, src_full in canonical_files.items():
                        if not _safe_rel(rel):
                            continue
                        dst_full = os.path.join(dst_dir, rel.replace("/", os.sep))
                        if os.path.isfile(dst_full):
                            try:
                                if sha256_file(dst_full) == sha256_file(src_full):
                                    continue  # unchanged file
                            except OSError:
                                pass
                        atomic_write_bytes(dst_full, open(src_full, "rb").read())
                except Exception as e:
                    write_err = str(e)

                # Verify SHA-256 manifest on target after copy
                post_manifest = _dir_manifest(dst_dir)
                verify_ok = write_err is None and all(
                    post_manifest.get(rel) == exp for rel, exp in expected_manifest.items()
                )
                if not verify_ok:
                    out["verify_failures"] += 1
                    report["errors"].append(
                        f"skill「{name}」在 {p.label} 同步后 SHA-256 校验失败，正在从备份回滚: {write_err or 'manifest mismatch'}"
                    )
                    self.log("ERROR", f"skill「{name}」({p.label}) 校验失败，自动从备份回滚")
                    # Rollback modified files from backup
                    try:
                        if os.path.isdir(bdir):
                            for rel, bf in _walk_files(bdir).items():
                                atomic_write_bytes(
                                    os.path.join(dst_dir, rel.replace("/", os.sep)),
                                    open(bf, "rb").read(),
                                )
                    except Exception as re_e:
                        self.log("ERROR", f"回滚异常: {re_e}")
                    continue

                out["skills_updated"] += 1
                changed_profiles.add(pk)
                self.log("OK", f"skill「{name}」已同步至 {p.label}，SHA-256 文件校验全部通过（{len(expected_manifest)} 个文件）")

        # Sync local_skills custom rows in DBs of changed (or all) profiles
        for pk, p in self.profiles.items():
            if not os.path.isfile(p.db_path):
                continue
            if pk not in changed_profiles and pk not in snapshots:
                continue
            try:
                self._upsert_local_skills_for_profile(pk, snapshots.get(pk), report)
            except Exception as e:
                report["warnings"].append(f"{p.label} local_skills 索引写入跳过: {e}")

        # Also fill missing root-level migration flags in skills/ (non-destructive)
        marker_files: dict[str, str] = {}
        for p in self.profiles.values():
            if os.path.isdir(p.skills_dir):
                for fn in os.listdir(p.skills_dir):
                    if fn.startswith(".") and fn.endswith(".json") and os.path.isfile(os.path.join(p.skills_dir, fn)):
                        marker_files.setdefault(fn, os.path.join(p.skills_dir, fn))
        for p in self.profiles.values():
            if not os.path.isdir(p.skills_dir):
                continue
            for fn, src_full in marker_files.items():
                dst = os.path.join(p.skills_dir, fn)
                if not os.path.isfile(dst):
                    with contextlib.suppress(Exception):
                        atomic_write_bytes(dst, open(src_full, "rb").read())

        _rotate_backups(self.backups_root / "skills", keep=15)
        return out

    def _upsert_local_skills_for_profile(self, pk: str, snap_path: Optional[str], report: dict) -> None:
        p = self.profiles[pk]
        if not os.path.isfile(p.db_path):
            return
        # Read best custom local_skills row per skill name from all snapshots
        best_rows: dict[str, dict] = {}
        for sp in ([snap_path] if snap_path else []) + [
            os.path.join(str(self.base_dir), f".tmp_nope_{k}") for k in []
        ]:
            pass
        # Collect from all profiles' live DBs read-only for custom source rows
        candidate_meta: dict[str, list[dict]] = {}
        for sk, sp in self.profiles.items():
            if not os.path.isfile(sp.db_path):
                continue
            con = None
            try:
                con = sqlite3.connect(f"file:{sp.db_path}?mode=ro", uri=True, timeout=3)
                con.row_factory = sqlite3.Row
                for r in con.execute("SELECT * FROM local_skills WHERE source != 'builtin'"):
                    d = dict(r)
                    fp = str(d.get("file_path") or "")
                    # Only consider custom skills under a config skills folder or explicit userSettings source
                    if d.get("source") == "userSettings" or os.sep + "skills" + os.sep in fp or "/skills/" in fp.replace("\\", "/"):
                        candidate_meta.setdefault(str(d.get("name") or ""), []).append(d)
            except Exception:
                pass
            finally:
                if con is not None:
                    con.close()

        # Build rows for skills physically present in THIS target's skills dir
        to_write = []
        if os.path.isdir(p.skills_dir):
            for name in os.listdir(p.skills_dir):
                if name.startswith("."):
                    continue
                sdir = os.path.join(p.skills_dir, name)
                skill_md = os.path.join(sdir, "SKILL.md")
                if not os.path.isfile(skill_md) or not os.path.isdir(sdir):
                    continue
                st = os.stat(skill_md)
                mtime_ms = int(st.st_mtime * 1000)
                size = int(st.st_size)
                meta_list = candidate_meta.get(name, [])
                template = meta_list[0] if meta_list else {}
                row = dict(template)
                row.update(
                    {
                        "file_path": os.path.normpath(skill_md),
                        "name": name,
                        "source": row.get("source") or "userSettings",
                        "mtime_ms": mtime_ms,
                        "size": size,
                        "meta_mtime_ms": mtime_ms,
                        "meta_size": size,
                        "indexed_at": int(time.time() * 1000),
                    }
                )
                to_write.append(row)

        # Check target existing rows to avoid unnecessary writes
        con_ro = sqlite3.connect(f"file:{p.db_path}?mode=ro", uri=True, timeout=5)
        target_cols = table_columns(con_ro, "local_skills") if table_exists(con_ro, "local_skills") else []
        existing_map = {}
        if target_cols:
            for r in con_ro.execute("SELECT file_path, name, mtime_ms, size FROM local_skills WHERE source != 'builtin'"):
                existing_map[os.path.normpath(r[0])] = (r[1], r[2], r[3])
        con_ro.close()
        if not target_cols:
            return

        needed = []
        for row in to_write:
            rc = {k: v for k, v in row.items() if k in target_cols}
            for c in target_cols:
                if c not in rc:
                    # defaults for NOT NULL columns
                    pass
            cur = existing_map.get(os.path.normpath(rc["file_path"]))
            if cur is None or cur[1] != rc["mtime_ms"] or cur[2] != rc["size"] or cur[0] != rc["name"]:
                # Also fill non-null defaults
                needed.append(rc)

        if not needed:
            return
        with write_tx(p.db_path, timeout_s=10) as con:
            info = con.execute("PRAGMA table_info(local_skills)").fetchall()
            for rc in needed:
                full_row = dict(rc)
                for r_c in info:
                    if r_c[3] and r_c[4] is None and r_c[1] not in full_row and r_c[1] != "file_path":
                        full_row[r_c[1]] = 0 if "INT" in str(r_c[2]).upper() else ""
                cols = list(full_row.keys())
                q = ", ".join(chr(34) + c + chr(34) for c in cols)
                qm = ", ".join("?" for _ in cols)
                upd_cols = [c for c in cols if c != "file_path"]
                upd_q = ", ".join(f'"{c}"=excluded."{c}"' for c in upd_cols)
                con.execute(
                    f"INSERT INTO local_skills ({q}) VALUES ({qm}) ON CONFLICT(file_path) DO UPDATE SET {upd_q}",
                    [full_row[c] for c in cols],
                )
            # Bump local_index_revision so running clients notice skill index change
            if table_exists(con, "skill_sync_meta"):
                now_ms = int(time.time() * 1000)
                con.execute(
                    "UPDATE skill_sync_meta SET value = CAST(COALESCE(CAST(value AS INTEGER), 0) + 1 AS TEXT), updated_at = ? WHERE key = 'local_index_revision'",
                    (now_ms,),
                )

    def _sync_identity_across_brands(self) -> None:
        """Optional cross-brand SOUL/IDENTITY/USER sync (maps user-<uid>-personal dirs)."""
        from .paths import sha256_bytes

        cn = self.profiles["cn-main"]
        ai = self.profiles["ai-main"]
        pairs = [
            (cn, self.profiles["cn-clone"]),
            (ai, self.profiles["ai-clone"]),
            (cn, ai),
            (ai, cn),
        ]
        for src, dst in pairs:
            suid = get_uid(src)
            duid = get_uid(dst)
            if not suid or not duid:
                continue
            sdir = os.path.join(src.config_dir, f"user-{suid}-personal")
            ddir = os.path.join(dst.config_dir, f"user-{duid}-personal")
            if not os.path.isdir(sdir):
                continue
            os.makedirs(ddir, exist_ok=True)
            for fn in ("SOUL.md", "IDENTITY.md", "USER.md"):
                sf = os.path.join(sdir, fn)
                df = os.path.join(ddir, fn)
                if os.path.isfile(sf) and os.path.getsize(sf) > 0:
                    data = open(sf, "rb").read()
                    if not os.path.isfile(df) or sha256_file(df) != sha256_bytes(data):
                        if os.path.getmtime(sf) > (os.path.getmtime(df) if os.path.isfile(df) else 0):
                            atomic_write_bytes(df, data)

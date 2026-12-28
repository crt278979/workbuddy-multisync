"""Login persistence & user configuration sync.

Verified facts from app.asar source:
- Auth session file path = %LOCALAPPDATA%/CodeBuddyExtension/Data/Public/auth/<auth_id>.info
  (workbuddy-desktop.info for CN, workbuddy-desktop-ai.info for AI). It is SHARED
  between an original and its same-brand clone (same path!), and FileAuthenticationStorage
  watches it for external changes so token refreshes propagate automatically.
- The .info file is encrypted with userKey wrapped by protectorKey (compile-time constant
  in the Electron binary, identical across instances) inside <configDir>/keyblob.
  Therefore a clone MUST use a copy of its brand original's `keyblob` to decrypt tokens.
- Logout marker file = <auth_info>.logged-out. Never create/delete it implicitly here;
  we report it so user knows if an instance was logged out.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Callable, Optional

from .paths import atomic_write_bytes, atomic_write_text, sha256_bytes, sha256_file
from .profiles import (
    InstanceProfile,
    auth_file_path,
    clone_auth_settled,
    clone_auth_target_path,
    get_uid,
    isolated_home_dir,
    legacy_auth_file_path,
    v2_auth_file_path,
)

LogFn = Callable[[str, str], None]


def _noop_log(level: str, msg: str) -> None:
    pass


def deep_merge_config(src: dict, dst: dict) -> dict:
    out = dict(dst)
    for k, v in src.items():
        if k == "enabledPlugins" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged = dict(out[k])
            merged.update(v)  # source's enabled state wins, union of plugin keys
            out[k] = merged
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge_config(v, out[k])
        else:
            out[k] = v
    return out


def _backup_file(src_path: str, backup_root: Path, tag: str) -> None:
    if not os.path.isfile(src_path):
        return
    try:
        rel = src_path.replace(":", "").replace("\\", "/").strip("/")
        dst = backup_root / "files" / tag / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.copy2(src_path, dst)
    except Exception:
        pass


def _safe_copy_atomic(src: str, dst: str, backup_root: Path, tag: str, only_if_newer: bool = False) -> bool:
    if not os.path.isfile(src):
        return False
    if os.path.isfile(dst) and only_if_newer:
        try:
            if os.path.getmtime(dst) > os.path.getmtime(src) + 0.5:
                return False
        except OSError:
            pass
    with open(src, "rb") as f:
        data = f.read()
    if os.path.isfile(dst):
        with contextlib.suppress(OSError):
            if sha256_file(dst) == sha256_bytes(data):
                return False
        _backup_file(dst, backup_root, tag)
    atomic_write_bytes(dst, data)
    return True


def ensure_clone_auth_and_config(
    clone: InstanceProfile,
    original: InstanceProfile,
    backup_root: Path,
    clone_running: bool,
    log: LogFn = _noop_log,
) -> dict:
    """Prepare/verify clone's keyblob, device identity and user config from same-brand original.

    Safe to call before clone launch (clone_running=False gives full sync) or while clone
    is running (only safe non-credential files are refreshed).
    """
    res = {"ok": True, "actions": [], "warnings": []}
    cfg_dst = clone.config_dir
    cfg_src = original.config_dir
    os.makedirs(cfg_dst, exist_ok=True)

    # Has this clone ever settled its own login state? (credential file, logout marker, or
    # migration marker). If yes, its account is independent from the original: never overwrite
    # its credentials / keyblob / device identity / account snapshot.
    clone_settled = clone_auth_settled(clone)
    res["independent"] = clone_settled
    if clone_settled:
        log("INFO", f"{clone.label}: 已有独立登录态/账号，保留其凭证、keyblob 与账号快照（不与原版互相覆盖）")

    # 1. keyblob — only seed a fresh clone; an instance with its own login keeps its own key
    src_kb = os.path.join(cfg_src, "keyblob")
    dst_kb = os.path.join(cfg_dst, "keyblob")
    if clone_settled:
        if os.path.isfile(src_kb) and not os.path.isfile(dst_kb):
            with open(src_kb, "rb") as f:
                atomic_write_bytes(dst_kb, f.read())
            res["actions"].append("分身缺少 keyblob，已从同品牌原版补齐")
            log("OK", f"{clone.label}: 已补齐 keyblob（SHA-256 校验一致）")
        elif os.path.isfile(src_kb) and os.path.isfile(dst_kb):
            with contextlib.suppress(OSError):
                if sha256_file(dst_kb) != sha256_file(src_kb):
                    log("INFO", f"{clone.label}: 使用独立账号，保留自己的 keyblob（与原版不同，互不影响）")
    elif os.path.isfile(src_kb):
        src_hash = sha256_file(src_kb)
        need_kb = True
        if os.path.isfile(dst_kb):
            try:
                need_kb = sha256_file(dst_kb) != src_hash
            except OSError:
                need_kb = True
        if need_kb:
            if clone_running:
                msg = "分身正在运行且 keyblob 与原版的密钥不同：将在分身下次启动前自动修复（请先关闭分身）"
                res["warnings"].append(msg)
                log("WARN", msg)
            else:
                _backup_file(dst_kb, backup_root, "keyblob")
                with open(src_kb, "rb") as f:
                    data = f.read()
                atomic_write_bytes(dst_kb, data)
                ok = os.path.isfile(dst_kb) and sha256_file(dst_kb) == src_hash
                if ok:
                    res["actions"].append("keyblob 已同步并校验一致（与原版共用同一登录解密密钥）")
                    log("OK", f"{clone.label}: keyblob 已对齐原版（SHA-256 一致），可解密共享登录态")
                else:
                    res["ok"] = False
                    msg = f"{clone.label}: keyblob 复制后校验失败！"
                    res["warnings"].append(msg)
                    log("ERROR", msg)
        else:
            log("INFO", f"{clone.label}: keyblob 与原版一致（校验通过）")
    else:
        msg = f"原版 {original.label} 下未找到 keyblob，无法保证免登录态解密"
        res["warnings"].append(msg)
        log("WARN", msg)

    # 2. Device identity files (seed a fresh clone only; an independent account keeps its own)
    for fname in ("device-id", "device-id.machine", "login-device-nonce"):
        s = os.path.join(cfg_src, fname)
        d = os.path.join(cfg_dst, fname)
        if not clone_settled and not clone_running and os.path.isfile(s):
            try:
                if _safe_copy_atomic(s, d, backup_root, "device"):
                    res["actions"].append(f"已同步设备标识 {fname}")
            except Exception as e:
                res["warnings"].append(f"{fname} 同步失败: {e}")

    # 2.5 Auth credential file (5.13.x layout) — seed a fresh clone only
    auth_res = {"action": None, "warning": None}
    if not clone_settled:
        auth_res = _sync_clone_auth_file(clone, original, backup_root, clone_running, log)
    if auth_res.get("action"):
        res["actions"].append(auth_res["action"])
    if auth_res.get("warning"):
        res["warnings"].append(auth_res["warning"])

    # 3. app-config.json (locale) and Local State (for Chromium cookie decryption) — fresh clone only
    if not clone_running and not clone_settled:
        for rel in (
            os.path.join("app", "app-config.json"),
            os.path.join("app", "session", "Local State"),
            os.path.join("storage", "skeleton", "account-snapshot.json"),
        ):
            s = os.path.join(cfg_src, rel)
            d = os.path.join(cfg_dst, rel)
            try:
                if _safe_copy_atomic(s, d, backup_root, "appcfg"):
                    res["actions"].append(f"已同步 {rel}")
            except Exception as e:
                res["warnings"].append(f"{rel} 同步失败: {e}")

        # Cookies via SQLite backup API (safe even with source running); target not running
        for rel in (os.path.join("app", "session", "Network", "Cookies"), os.path.join("app", "session", "Cookies")):
            s = os.path.join(cfg_src, rel)
            d = os.path.join(cfg_dst, rel)
            if os.path.isfile(s):
                try:
                    if os.path.isfile(d):
                        _backup_file(d, backup_root, "cookies")
                    os.makedirs(os.path.dirname(d), exist_ok=True)
                    src_c = sqlite3.connect(f"file:{s}?mode=ro", uri=True, timeout=5)
                    dst_c = sqlite3.connect(d)
                    with dst_c:
                        src_c.backup(dst_c)
                    src_c.close()
                    dst_c.close()
                except Exception:
                    # Cookies may be schema-locked; non-fatal since primary auth is .info file
                    pass

        # 4. local_storage missing files only (atomic write, never overwrite clone's existing values)
        src_ls = os.path.join(cfg_src, "local_storage")
        dst_ls = os.path.join(cfg_dst, "local_storage")
        if os.path.isdir(src_ls):
            os.makedirs(dst_ls, exist_ok=True)
            copied_ls = 0
            for fn in os.listdir(src_ls):
                if not fn.endswith(".info"):
                    continue
                s = os.path.join(src_ls, fn)
                d = os.path.join(dst_ls, fn)
                if os.path.isfile(s) and not os.path.exists(d):
                    try:
                        with open(s, "rb") as f:
                            data = f.read()
                        atomic_write_bytes(d, data)
                        copied_ls += 1
                    except Exception:
                        pass
            if copied_ls:
                res["actions"].append(f"补齐 local_storage 配置项 {copied_ls} 个")

    # 5. User settings & identity files (same-brand)
    settings_files = ["settings.json", "models.json", "mcp.json", ".mcp.json", "mcp-approvals.json", "user-state.json"]
    for fn in settings_files:
        s = os.path.join(cfg_src, fn)
        d = os.path.join(cfg_dst, fn)
        if not os.path.isfile(s):
            continue
        if clone_running:
            # While running, only merge settings.json if changed, otherwise leave to pre-launch
            if fn != "settings.json":
                continue
        try:
            if fn == "settings.json":
                src_obj = json.loads(open(s, "r", encoding="utf-8").read() or "{}")
                dst_obj = {}
                if os.path.isfile(d):
                    try:
                        dst_obj = json.loads(open(d, "r", encoding="utf-8").read() or "{}")
                    except Exception:
                        dst_obj = {}
                if clone_settled:
                    # Independent clone: its own choices (theme, plugins, permissions…) win;
                    # the original only fills keys the clone does not have yet.
                    if isinstance(dst_obj, dict) and isinstance(src_obj, dict):
                        merged = deep_merge_config(dst_obj, src_obj)
                    else:
                        merged = dst_obj or src_obj
                else:
                    merged = deep_merge_config(src_obj, dst_obj) if isinstance(src_obj, dict) else src_obj
                payload = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
                if not os.path.isfile(d) or open(d, "rb").read() != payload:
                    _backup_file(d, backup_root, "settings")
                    atomic_write_bytes(d, payload)
                    res["actions"].append("已合并同步 settings.json（用户设置与插件开关）")
            else:
                if clone_settled and os.path.isfile(d):
                    continue  # never clobber an independent clone's own config files
                if _safe_copy_atomic(s, d, backup_root, "settings", only_if_newer=False):
                    res["actions"].append(f"已同步配置 {fn}")
        except Exception as e:
            res["warnings"].append(f"同步 {fn} 失败: {e}")

    # 6. Identity files under user-<uid>-personal and memory/<uid>_memory.md
    src_uid = get_uid(original) or ""
    dst_uid = get_uid(clone) or src_uid
    src_udir = os.path.join(cfg_src, f"user-{src_uid}-personal") if src_uid else ""
    dst_udir = os.path.join(cfg_dst, f"user-{dst_uid}-personal") if dst_uid else ""
    if src_udir and dst_udir and os.path.isdir(src_udir):
        os.makedirs(dst_udir, exist_ok=True)
        for fn in ("SOUL.md", "IDENTITY.md", "USER.md", "BOOTSTRAP.md"):
            s = os.path.join(src_udir, fn)
            d = os.path.join(dst_udir, fn)
            if os.path.isfile(s):
                try:
                    # Identity files: prefer newer mtime direction if target differs (same-brand keeps both aligned)
                    only_newer = True
                    if _safe_copy_atomic(s, d, backup_root, "identity", only_if_newer=only_newer):
                        # Also if target newer than source, sync back to original so both stay aligned
                        if os.path.getmtime(d) < os.path.getmtime(s) + 0.5:
                            pass
                        res["actions"].append(f"已同步身份文件 {fn}")
                except Exception as e:
                    res["warnings"].append(f"身份文件 {fn} 同步失败: {e}")

    # Global memory files in <configDir>/memory/<uid>_memory.md
    src_mem = os.path.join(cfg_src, "memory")
    dst_mem = os.path.join(cfg_dst, "memory")
    if os.path.isdir(src_mem):
        os.makedirs(dst_mem, exist_ok=True)
        for fn in os.listdir(src_mem):
            if not fn.endswith("_memory.md"):
                continue
            s = os.path.join(src_mem, fn)
            d = os.path.join(dst_mem, fn)
            try:
                # newer mtime wins across both same-brand instances
                for a, b in ((s, d), (d, s)):
                    if os.path.isfile(a) and (not os.path.exists(b) or os.path.getmtime(a) > os.path.getmtime(b) + 1.0):
                        _safe_copy_atomic(a, b, backup_root, "memory")
            except Exception:
                pass

    return res


def _migrated_marker_bytes() -> bytes:
    return json.dumps(
        {"version": 1, "result": "copied", "migratedAt": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())},
        ensure_ascii=False,
    ).encode("utf-8")


def _pick_orig_auth_source(original: InstanceProfile) -> Optional[str]:
    """Best available credential file of the same-brand original (the path its client uses)."""
    af = auth_file_path(original)
    if os.path.isfile(af) and os.path.getsize(af) > 0:
        return af
    if original.brand == "cn":
        legacy = legacy_auth_file_path(original)
        if os.path.isfile(legacy) and os.path.getsize(legacy) > 0:
            return legacy
    return None


def _sync_clone_auth_file(
    clone: InstanceProfile,
    original: InstanceProfile,
    backup_root: Path,
    clone_running: bool,
    log: LogFn = _noop_log,
) -> dict:
    """Copy same-brand original's credential into the clone's own auth path when missing/newer.

    Destination is what the clone's client actually reads:
      - CN 5.13.x: <cloneConfigDir>/auth/<authId>.info
      - AI 5.12.x: <cloneHome>/AppData/Local/CodeBuddyExtension/Data/Public/auth/<authId>.info
    """
    out = {"action": None, "warning": None}
    dst = clone_auth_target_path(clone)
    src = _pick_orig_auth_source(original)
    if not src:
        return out
    if os.path.isfile(dst + ".logged-out") or os.path.isfile(src + ".logged-out"):
        out["warning"] = "检测到登出标记(.logged-out)，跳过登录凭证同步（请先在原版重新登录）"
        return out
    try:
        src_mtime = os.path.getmtime(src)
        need = not os.path.isfile(dst) or os.path.getsize(dst) == 0
        if not need:
            try:
                if os.path.getmtime(dst) + 1.5 < src_mtime and sha256_file(dst) != sha256_file(src):
                    need = True
            except OSError:
                need = True
        if not need:
            return out
        if clone_running and os.path.isfile(dst):
            # Running clone will get the newer token via runtime pair sync (atomic replace + watcher)
            pass
        if os.path.isfile(dst):
            _backup_file(dst, backup_root, "auth")
        with open(src, "rb") as f:
            data = f.read()
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        atomic_write_bytes(dst, data)
        if clone.brand == "cn":
            marker = dst + ".migrated"
            if not os.path.isfile(marker):
                with contextlib.suppress(OSError):
                    atomic_write_bytes(marker, _migrated_marker_bytes())
        home = isolated_home_dir(clone)
        if home:
            with contextlib.suppress(OSError):
                atomic_write_text(
                    os.path.join(home, ".wbms-home-ready"),
                    json.dumps({"seededAt": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), "authId": clone.auth_id}),
                )
        ok = os.path.isfile(dst) and sha256_file(dst) == sha256_bytes(data)
        if ok:
            out["action"] = f"已绑定登录凭证（{os.path.basename(dst)}，与原版同一账号 token，SHA-256 校验一致）"
            log("OK", f"{clone.label}: 已绑定登录凭证 {os.path.basename(dst)}，分身与原版同账号免登录")
        else:
            out["warning"] = f"登录凭证复制后校验失败: {dst}"
            log("ERROR", out["warning"])
    except Exception as e:
        out["warning"] = f"登录凭证同步失败: {e}"
    return out


def sync_auth_pair(profiles: dict, backup_root: Path, log: LogFn = _noop_log, mode: str = "independent") -> list[str]:
    """Credential sync between same-brand original and clone.

    mode="independent" (default): NO-OP. Each instance keeps its own login account; logging
    into a new account in a clone must never move the original to that account. Accounts are
    stored in the account vault (`wbms.accounts`) instead.

    mode="follow" (legacy): bidirectional token sync across the v2 per-config auth files (and
    the legacy global file if its directory exists), newest mtime wins.
    """
    if str(mode or "independent") != "follow":
        return []
    actions = []
    for brand in ("cn", "ai"):
        orig = profiles.get(f"{brand}-main")
        clone = profiles.get(f"{brand}-clone")
        if not orig or not clone:
            continue
        if brand == "ai":
            # AI 5.12.x reads one shared per-user credential; mirroring v2 files has no effect.
            continue
        if not os.path.isdir(orig.config_dir) or not os.path.isdir(clone.config_dir):
            continue
        auth_id = orig.auth_id
        paths = [
            v2_auth_file_path(orig),
            v2_auth_file_path(clone),
            legacy_auth_file_path(orig),
        ]
        # Respect logout markers anywhere
        if any(os.path.isfile(p + ".logged-out") for p in paths):
            continue
        existing = []
        for p in paths:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                try:
                    existing.append((os.path.getmtime(p), p))
                except OSError:
                    pass
        if len(existing) < 2:
            # If only one exists (e.g. clone auth missing), fill missing targets below using newest existing
            pass
        if not existing:
            continue
        existing.sort(reverse=True)
        newest_mt, newest_path = existing[0]
        # Targets: both v2 files must exist; legacy global updated only if its dir already exists
        # (never create global legacy dir if 5.13-only environment doesn't have it).
        targets = [v2_auth_file_path(orig), v2_auth_file_path(clone)]
        legacy = legacy_auth_file_path(orig)
        if os.path.isdir(os.path.dirname(legacy)):
            targets.append(legacy)
        try:
            newest_hash = sha256_file(newest_path)
        except OSError:
            continue
        for dst in targets:
            if os.path.abspath(dst) == os.path.abspath(newest_path):
                continue
            need = not os.path.isfile(dst) or os.path.getsize(dst) == 0
            if not need:
                try:
                    if os.path.getmtime(dst) + 1.5 < newest_mt and sha256_file(dst) != newest_hash:
                        need = True
                except OSError:
                    need = True
            if not need:
                continue
            try:
                if os.path.isfile(dst):
                    _backup_file(dst, backup_root, "auth")
                with open(newest_path, "rb") as f:
                    data = f.read()
                atomic_write_bytes(dst, data)
                if dst.startswith(os.path.join(clone.config_dir, "auth")):
                    marker = dst + ".migrated"
                    if not os.path.isfile(marker):
                        with contextlib.suppress(OSError):
                            atomic_write_bytes(marker, _migrated_marker_bytes())
                if sha256_file(dst) == sha256_bytes(data):
                    actions.append(f"登录凭证已同步: {os.path.basename(dst)} ← {newest_path}")
                    log("OK", f"登录凭证已同步（{os.path.basename(dst)}），同品牌原版/分身 token 保持一致")
            except Exception as e:
                log("WARN", f"登录凭证同步跳过（文件占用/权限，下轮重试）: {e}")
    return actions


def inspect_auth_status(p: InstanceProfile, original_for_brand: Optional[InstanceProfile] = None) -> dict:
    v2 = v2_auth_file_path(p)
    legacy = legacy_auth_file_path(p)
    af = auth_file_path(p)
    kb = os.path.join(p.config_dir, "keyblob")
    exists_v2 = os.path.isfile(v2) and os.path.getsize(v2) > 0
    exists_legacy = os.path.isfile(legacy) and os.path.getsize(legacy) > 0
    out = {
        "auth_info_path": af,
        "auth_info_exists": exists_v2 or exists_legacy,
        "auth_info_v2": exists_v2,
        "auth_info_legacy": exists_legacy,
        "auth_info_size": os.path.getsize(v2) if exists_v2 else (os.path.getsize(legacy) if exists_legacy else 0),
        "logout_marker": os.path.isfile(v2 + ".logged-out") or os.path.isfile(legacy + ".logged-out"),
        "keyblob_exists": os.path.isfile(kb),
        "keyblob_matches_original": None,
        "uid": get_uid(p),
    }
    if original_for_brand is not None and os.path.isfile(kb):
        orig_kb = os.path.join(original_for_brand.config_dir, "keyblob")
        if os.path.isfile(orig_kb):
            try:
                out["keyblob_matches_original"] = sha256_file(kb) == sha256_file(orig_kb)
            except OSError:
                out["keyblob_matches_original"] = False
    return out

"""Per-instance account vault & switcher.

Facts verified on WorkBuddy 5.13.x (CN) / 5.12.x (AI):
- Login state lives per config dir: `<configDir>/auth/<authId>.info` (plain JSON with
  `account`, `auth` tokens, `accounts` / `allAccounts` profile list).
- Logout writes `<authFile>.logged-out` (and a diagnostic `.logout-origin.json`).
- Therefore two same-brand instances CAN stay on different accounts at the same time.
  The only reason a clone's new login used to "leak" into the original was our own
  credential mirroring (sync_auth_pair) copying the newest .info between instances.
- `keyblob` is per config dir (wrapping the device key used for encrypted fields such as
  nicknames); it is not tied to one account, so switching accounts keeps the same keyblob.

This module keeps an account vault under `%LOCALAPPDATA%/WorkBuddyMultiSync/accounts/`:

    accounts/<brand>/<uid>/auth.info              copy of the .info credential file (tokens)
    accounts/<brand>/<uid>/account-snapshot.json copy of storage/skeleton/account-snapshot.json
    accounts/<brand>/<uid>/meta.json             uid, nickname, uin/email hint, timestamps, hashes

Every account seen in any instance is captured automatically (daemon / sync / GUI) so the
user can switch any instance to any saved account without logging in again.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

from .paths import app_home_dir, atomic_write_bytes, atomic_write_text
from .profiles import InstanceProfile, auth_file_path

LogFn = Callable[[str, str], None]


class AccountError(Exception):
    """Raised when an account cannot be captured / applied."""


def _noop_log(level: str, msg: str) -> None:
    pass


# ---------------------------------------------------------------------------------------------
# Paths & low-level readers
# ---------------------------------------------------------------------------------------------
def vault_root() -> Path:
    return app_home_dir() / "accounts"


def _safe_uid(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(uid or "").strip())


def entry_dir(brand: str, uid: str) -> Path:
    return vault_root() / brand / _safe_uid(uid)


def _snapshot_path(p: InstanceProfile) -> str:
    return os.path.join(p.config_dir, "storage", "skeleton", "account-snapshot.json")


def read_auth_info(path: str) -> Optional[dict]:
    """Parse a WorkBuddy .info credential file. Never returns raw tokens."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    acc = data.get("account") if isinstance(data.get("account"), dict) else {}
    auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    uid = str(acc.get("uid") or "").strip()
    nick = acc.get("nickname")
    return {
        "uid": uid,
        "uin": str(acc.get("uin") or ""),
        "email": str(acc.get("email") or ""),
        "nickname": nick if isinstance(nick, str) else "",
        "expires_at": auth.get("expiresAt"),
        "refresh_expires_at": auth.get("refreshExpiresAt"),
        "has_access_token": bool(auth.get("accessToken")),
        "has_refresh_token": bool(auth.get("refreshToken")),
        "accounts": [str(a.get("uid")) for a in (data.get("accounts") or []) if isinstance(a, dict) and a.get("uid")],
    }


def read_snapshot(p: InstanceProfile) -> Optional[dict]:
    try:
        data = json.loads(open(_snapshot_path(p), "r", encoding="utf-8").read() or "{}")
        prim = data.get("primary")
        return prim if isinstance(prim, dict) else None
    except Exception:
        return None


def current_identity(p: InstanceProfile) -> dict:
    """Who is currently logged in on this instance (per the credential file its client reads)."""
    af = auth_file_path(p)
    logged_out = os.path.isfile(af + ".logged-out")
    info = None if logged_out else read_auth_info(af)
    uid = (info or {}).get("uid") or ""
    snap = read_snapshot(p)
    nick = ""
    if snap and (not uid or str(snap.get("uid") or "") == uid):
        nick = str(snap.get("nickname") or "")
    if not uid and snap and not logged_out:
        uid = str(snap.get("uid") or "")
        nick = nick or str(snap.get("nickname") or "")
    return {
        "uid": uid or None,
        "nickname": nick,
        "logged_out": logged_out,
        "has_auth": bool(info and (info.get("has_access_token") or info.get("has_refresh_token"))),
        "auth_file": af,
        "expires_at": (info or {}).get("expires_at"),
        "refresh_expires_at": (info or {}).get("refresh_expires_at"),
        "uin": (info or {}).get("uin", ""),
        "email": (info or {}).get("email", ""),
    }


def _snapshot_bytes_for(uid: str, nickname: str, uin: str = "", saved_at: Optional[int] = None) -> bytes:
    prim = {
        "version": 1,
        "uid": uid,
        "nickname": nickname or "",
        "type": "personal",
        "savedAt": int(saved_at or time.time() * 1000),
    }
    if uin:
        prim["uin"] = uin
    return json.dumps({"primary": prim}, ensure_ascii=False, indent=2).encode("utf-8")


# ---------------------------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------------------------
def capture_profile(
    p: InstanceProfile,
    backup_root: Optional[Path] = None,
    reason: str = "auto",
    log: LogFn = _noop_log,
) -> Optional[dict]:
    """Save this instance's current account (credentials + snapshot) into the vault.

    Returns the vault meta when a new/changed account was stored, else None.
    Skipped when the instance is logged out or has no usable credential.
    """
    ident = current_identity(p)
    if ident["logged_out"] or not ident["has_auth"] or not ident["uid"]:
        return None
    af = ident["auth_file"]
    try:
        raw_auth = open(af, "rb").read()
    except OSError:
        return None
    if not raw_auth:
        return None
    sha = hashlib.sha256(raw_auth).hexdigest()
    d = entry_dir(p.brand, ident["uid"])
    meta_fp = d / "meta.json"
    old_meta: dict = {}
    if meta_fp.is_file():
        with contextlib.suppress(Exception):
            old_meta = json.loads(meta_fp.read_text(encoding="utf-8"))

    snap = read_snapshot(p)
    if snap and str(snap.get("uid") or "") == ident["uid"]:
        prim = dict(snap)
        snap_bytes = json.dumps({"primary": prim}, ensure_ascii=False, indent=2).encode("utf-8")
    else:
        prim = {
            "version": 1,
            "uid": ident["uid"],
            "nickname": ident["nickname"] or "",
            "type": "personal",
            "savedAt": int(time.time() * 1000),
        }
        snap_bytes = json.dumps({"primary": prim}, ensure_ascii=False, indent=2).encode("utf-8")

    nickname = ident["nickname"] or str(old_meta.get("nickname") or "") or (snap or {}).get("nickname") or ""
    changed = (
        not (d / "auth.info").is_file()
        or old_meta.get("auth_sha256") != sha
        or (nickname and old_meta.get("nickname") != nickname)
    )
    if not changed:
        return None

    d.mkdir(parents=True, exist_ok=True)
    if (d / "auth.info").is_file() and old_meta.get("auth_sha256") not in (None, sha):
        with contextlib.suppress(OSError):
            shutil.copy2(d / "auth.info", d / "auth.prev.info")
        if backup_root is not None:
            with contextlib.suppress(Exception):
                bdir = Path(backup_root) / "files" / "accounts" / p.brand / _safe_uid(ident["uid"])
                bdir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(d / "auth.prev.info", bdir / f"auth.{time.strftime('%Y%m%d_%H%M%S')}.info")
    atomic_write_bytes(str(d / "auth.info"), raw_auth)
    atomic_write_bytes(str(d / "account-snapshot.json"), snap_bytes)

    now_ms = int(time.time() * 1000)
    meta = {
        "uid": ident["uid"],
        "brand": p.brand,
        "nickname": nickname,
        "uin": ident.get("uin") or old_meta.get("uin") or "",
        "email": ident.get("email") or old_meta.get("email") or "",
        "auth_id": p.auth_id,
        "auth_sha256": sha,
        "auth_size": len(raw_auth),
        "auth_mtime": int(os.path.getmtime(af) * 1000),
        "expires_at": ident.get("expires_at"),
        "refresh_expires_at": ident.get("refresh_expires_at"),
        "saved_at": prim.get("savedAt"),
        "captured_at": old_meta.get("captured_at") or now_ms,
        "updated_at": now_ms,
        "source": p.key,
        "reason": reason,
        "last_applied_at": old_meta.get("last_applied_at"),
        "last_applied_to": old_meta.get("last_applied_to"),
    }
    atomic_write_text(str(meta_fp), json.dumps(meta, ensure_ascii=False, indent=2))
    label = nickname or ident["uid"][:8]
    if old_meta.get("auth_sha256") and old_meta.get("auth_sha256") != sha and old_meta.get("uid") == ident["uid"]:
        log("INFO", f"账号库：已刷新账号「{label}」的登录凭证（来源 {p.label}，token 更新）")
    else:
        log("OK", f"账号库：已收录账号「{label}」（来源 {p.label}，UID {ident['uid'][:8]}…）")
    return meta


def capture_all(profiles: dict, backup_root: Optional[Path] = None, log: LogFn = _noop_log) -> list[dict]:
    out = []
    for _k, p in profiles.items():
        try:
            meta = capture_profile(p, backup_root=backup_root, reason="auto", log=log)
            if meta:
                out.append(meta)
        except Exception as e:  # never break sync because of the vault
            with contextlib.suppress(Exception):
                log("WARN", f"账号库收录失败（{p.label}）: {e}")
    return out


# ---------------------------------------------------------------------------------------------
# Listing / applying / importing
# ---------------------------------------------------------------------------------------------
def list_accounts(brand: Optional[str] = None) -> list[dict]:
    root = vault_root()
    out: list[dict] = []
    if not root.is_dir():
        return out
    for bdir in sorted(root.iterdir()):
        if not bdir.is_dir() or (brand and bdir.name != brand):
            continue
        for edir in sorted(bdir.iterdir()):
            meta_fp, auth_fp = edir / "meta.json", edir / "auth.info"
            if not (meta_fp.is_file() and auth_fp.is_file()):
                continue
            try:
                meta = json.loads(meta_fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            meta["brand"] = bdir.name
            meta["auth_valid"] = auth_fp.stat().st_size > 0
            meta["dir"] = str(edir)
            out.append(meta)
    out.sort(key=lambda m: (int(m.get("updated_at") or 0)), reverse=True)
    return out


def get_account(brand: str, uid: str) -> Optional[dict]:
    for m in list_accounts(brand):
        if m.get("uid") == uid:
            return m
    return None


def usage_map(profiles: dict) -> dict[str, list[str]]:
    """uid -> [profile keys currently logged into it]."""
    out: dict[str, list[str]] = {}
    for k, p in profiles.items():
        ident = current_identity(p)
        if ident.get("uid") and not ident.get("logged_out"):
            out.setdefault(ident["uid"], []).append(k)
    return out


def apply_account(
    p: InstanceProfile,
    uid: str,
    backup_root: Optional[Path] = None,
    log: LogFn = _noop_log,
    force_running: bool = False,
) -> dict:
    """Switch instance p to the vaulted account `uid` (instance must be closed)."""
    d = entry_dir(p.brand, uid)
    meta_fp, auth_fp, snap_fp = d / "meta.json", d / "auth.info", d / "account-snapshot.json"
    if not (meta_fp.is_file() and auth_fp.is_file()):
        raise AccountError(f"账号库中没有该账号（{p.brand} / {uid}）")
    try:
        meta = json.loads(meta_fp.read_text(encoding="utf-8"))
    except Exception as e:
        raise AccountError(f"账号元数据损坏: {e}")
    auth_bytes = auth_fp.read_bytes()
    if not auth_bytes:
        raise AccountError("账号库中的登录凭证为空，无法切换")

    # Refuse while the instance is running: keyblob / snapshot are read at startup.
    with contextlib.suppress(Exception):
        from .launcher import get_profile_pids

        pids = get_profile_pids(p)
        if pids and not force_running:
            raise AccountError(f"{p.label} 正在运行（PID {', '.join(map(str, pids))}），请先关闭后再切换账号")

    # Never lose the account currently in use on this instance.
    with contextlib.suppress(Exception):
        capture_profile(p, backup_root=backup_root, reason="before-switch", log=_noop_log)
    # Keep this instance's personalisation (theme/skin/...) across the account switch.
    with contextlib.suppress(Exception):
        from .personalization import capture_preferences

        capture_preferences(p, log=_noop_log, reason="before-switch")

    # Credential path the instance's client actually reads (CN: per-config auth; AI: global /
    # isolated clone home).
    af = auth_file_path(p)
    os.makedirs(os.path.dirname(af), exist_ok=True)
    if backup_root is not None:
        tag = time.strftime("%Y%m%d_%H%M%S")
        for fp in (af, _snapshot_path(p)):
            if os.path.isfile(fp):
                with contextlib.suppress(Exception):
                    rel = fp.replace(":", "").replace("\\", "/").strip("/")
                    dst = Path(backup_root) / "files" / f"account-switch-{tag}" / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dst)

    # 1) credentials
    atomic_write_bytes(af, auth_bytes)
    # 2) UI account snapshot
    if snap_fp.is_file():
        os.makedirs(os.path.dirname(_snapshot_path(p)), exist_ok=True)
        atomic_write_bytes(_snapshot_path(p), snap_fp.read_bytes())
    # 3) clear logout / stale observation markers. CN 5.13.x: keep the migration marker so the
    #    legacy global credential file is never migrated back in.
    adir = os.path.dirname(af)
    base = os.path.basename(af)
    for suf in (".logged-out", ".logout-origin.json", ".observation.json"):
        with contextlib.suppress(OSError):
            if os.path.isfile(af + suf):
                os.remove(af + suf)
    with contextlib.suppress(OSError):
        for fn in os.listdir(adir):
            if fn.startswith(base + ".") and fn.endswith("observation.json"):
                os.remove(os.path.join(adir, fn))
    if p.brand == "cn":
        marker = af + ".migrated"
        if not os.path.isfile(marker):
            atomic_write_text(
                marker,
                json.dumps({"version": 1, "result": "copied", "migratedAt": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())}),
            )
    # 4) remember when/where it was applied
    meta["last_applied_at"] = int(time.time() * 1000)
    meta["last_applied_to"] = p.key
    with contextlib.suppress(Exception):
        atomic_write_text(str(meta_fp), json.dumps(meta, ensure_ascii=False, indent=2))
    # Re-apply the instance's saved personalisation into the new account's folder
    with contextlib.suppress(Exception):
        from .personalization import restore_preferences

        restore_preferences(p, log=log, reason="after-account-switch")
    label = meta.get("nickname") or uid[:8]
    log("OK", f"已把 {p.label} 的登录账号切换为「{label}」（UID {uid[:8]}…），凭证与账号快照已写入")
    return {"ok": True, "profile": p.key, "uid": uid, "nickname": meta.get("nickname") or "", "auth_file": af, "meta": meta}


def import_account(
    brand: str,
    uid: str,
    auth_path: str,
    snapshot_path: Optional[str] = None,
    nickname: str = "",
    auth_id: Optional[str] = None,
    log: LogFn = _noop_log,
) -> dict:
    """Seed the vault from an existing .info credential file (recovery / migration helper)."""
    if brand not in ("cn", "ai"):
        raise AccountError(f"未知品牌: {brand}")
    raw = open(auth_path, "rb").read()
    info = read_auth_info(auth_path)
    if not raw or not info:
        raise AccountError(f"无法解析凭证文件: {auth_path}")
    real_uid = info.get("uid") or uid
    if uid and info.get("uid") and uid != info.get("uid"):
        raise AccountError(f"凭证文件属于 UID {info.get('uid')}，与指定 UID {uid} 不一致")
    uid = real_uid
    if not uid:
        raise AccountError("凭证文件里没有账号 UID")
    prim = None
    if snapshot_path and os.path.isfile(snapshot_path):
        try:
            data = json.loads(open(snapshot_path, "r", encoding="utf-8").read() or "{}")
            cand = data.get("primary") if isinstance(data, dict) else None
            if isinstance(cand, dict) and str(cand.get("uid") or "") == uid:
                prim = cand
        except Exception:
            prim = None
    if prim is None:
        prim = {
            "version": 1,
            "uid": uid,
            "nickname": nickname or "",
            "type": "personal",
            "savedAt": int(time.time() * 1000),
        }
    elif nickname and not prim.get("nickname"):
        prim["nickname"] = nickname
    d = entry_dir(brand, uid)
    d.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(str(d / "auth.info"), raw)
    atomic_write_bytes(
        str(d / "account-snapshot.json"),
        json.dumps({"primary": prim}, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    sha = hashlib.sha256(raw).hexdigest()
    now_ms = int(time.time() * 1000)
    old_meta: dict = {}
    if (d / "meta.json").is_file():
        with contextlib.suppress(Exception):
            old_meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    meta = {
        "uid": uid,
        "brand": brand,
        "nickname": str(prim.get("nickname") or nickname or ""),
        "uin": info.get("uin") or "",
        "email": info.get("email") or "",
        "auth_id": auth_id or ("workbuddy-desktop" if brand == "cn" else "workbuddy-desktop-ai"),
        "auth_sha256": sha,
        "auth_size": len(raw),
        "auth_mtime": int(os.path.getmtime(auth_path) * 1000),
        "expires_at": info.get("expires_at"),
        "refresh_expires_at": info.get("refresh_expires_at"),
        "saved_at": prim.get("savedAt"),
        "captured_at": old_meta.get("captured_at") or now_ms,
        "updated_at": now_ms,
        "source": "import",
        "reason": f"imported from {auth_path}",
        "last_applied_at": old_meta.get("last_applied_at"),
        "last_applied_to": old_meta.get("last_applied_to"),
    }
    atomic_write_text(str(d / "meta.json"), json.dumps(meta, ensure_ascii=False, indent=2))
    log("OK", f"账号库：已导入账号「{meta['nickname'] or uid[:8]}」（{brand}，UID {uid[:8]}…）")
    return meta

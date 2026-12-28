"""Per-instance personalisation persistence (v1.3).

WorkBuddy stores UI personalisation (theme / skin / language / permission mode / tips …) in
``<configDir>/storage/user-<uid>-personal/global/preferences.json``.

Those preferences can be lost when:
  * a clone is re-seeded / its config files are refreshed from the original,
  * the user switches the account of an instance (a different ``user-<uid>`` folder is used),
  * instances are opened after a sync pass touched their config.

This module keeps a per-instance snapshot under the manager's data dir
(``personalization/<instance>.json``) and restores it (merging saved keys over the current
file so keys introduced by newer client versions survive) before launch / after account
switches. Capture is cheap (one tiny JSON file per instance) and runs on every daemon poll
and before any sync pass.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional

from .paths import app_home_dir, atomic_write_text

LogFn = Callable[[str, str], None]


def _noop(level: str, msg: str) -> None:
    pass


def prefs_vault_dir() -> Path:
    return app_home_dir() / "personalization"


def _safe_key(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))


def snapshot_path(profile_key: str) -> Path:
    return prefs_vault_dir() / f"{_safe_key(profile_key)}.json"


def _storage_dir(p) -> Path:
    return Path(p.config_dir) / "storage"


def current_preferences_path(p) -> Optional[str]:
    """Path of preferences.json for the instance's current account (or newest existing one)."""
    try:
        from .profiles import get_uid

        uid = get_uid(p) or ""
    except Exception:
        uid = ""
    storage = _storage_dir(p)
    if uid:
        cand = storage / f"user-{uid}-personal" / "global" / "preferences.json"
        if cand.is_file():
            return str(cand)
        return str(cand)  # may not exist yet; restore can create it
    # unknown uid: newest existing user-*-personal/global/preferences.json
    best: Optional[str] = None
    best_m = -1.0
    if storage.is_dir():
        try:
            for d in storage.iterdir():
                if d.is_dir() and d.name.startswith("user-") and d.name.endswith("-personal"):
                    fp = d / "global" / "preferences.json"
                    if fp.is_file():
                        m = fp.stat().st_mtime
                        if m > best_m:
                            best_m = m
                            best = str(fp)
        except OSError:
            pass
    return best


def _load_json_dict(path: str) -> Optional[dict]:
    try:
        if not os.path.isfile(path):
            return None
        data = json.loads(Path(path).read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _deep_merge(winner: dict, loser: dict) -> dict:
    """Return merged dict where every key present in ``winner`` wins."""
    out = dict(loser)
    for k, v in winner.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(v, out[k])
        else:
            out[k] = v
    return out


def load_snapshot(profile_key: str) -> Optional[dict]:
    data = _load_json_dict(str(snapshot_path(profile_key)))
    if not data or not isinstance(data.get("prefs"), dict):
        return None
    return data


def capture_preferences(p, log: LogFn = _noop, reason: str = "") -> bool:
    """Save the instance's current preferences.json into its personalisation snapshot."""
    src = current_preferences_path(p)
    if not src:
        return False
    cur = _load_json_dict(src)
    if cur is None:
        return False
    old = load_snapshot(p.key)
    if old and isinstance(old.get("prefs"), dict):
        # Current file wins; keys missing from it (e.g. reset by a config refresh) are kept.
        merged = _deep_merge(cur, old["prefs"])
    else:
        merged = cur
    snap = {
        "key": p.key,
        "label": p.label,
        "uid": _uid_of(p),
        "saved_at": time.time(),
        "saved_at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
        "prefs": merged,
    }
    old_prefs = (old or {}).get("prefs")
    if old_prefs == merged:
        # Content unchanged: only bump saved_at if the file changed more recently than snapshot
        try:
            if old and os.path.getmtime(src) <= float(old.get("saved_at") or 0) + 0.5:
                return False
        except OSError:
            pass
    try:
        atomic_write_text(str(snapshot_path(p.key)), json.dumps(snap, ensure_ascii=False, indent=2))
        return True
    except Exception:
        return False


def _uid_of(p) -> str:
    try:
        from .profiles import get_uid

        return get_uid(p) or ""
    except Exception:
        return ""


def restore_preferences(p, log: LogFn = _noop, reason: str = "", force: bool = False) -> dict:
    """Apply the saved personalisation snapshot onto the instance's current preferences.json.

    Saved keys win over the current file; keys only present in the current file are kept.
    Returns {"action": "restored"|"created"|"unchanged"|"none", "keys": n}.
    """
    snap = load_snapshot(p.key)
    if not snap:
        return {"action": "none", "keys": 0}
    saved = snap.get("prefs") or {}
    if not saved:
        return {"action": "none", "keys": 0}
    dst = current_preferences_path(p)
    if not dst:
        return {"action": "none", "keys": 0}
    cur = _load_json_dict(dst)
    if cur is None:
        # Missing file (e.g. new account folder): create it with the saved preferences
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            atomic_write_text(dst, json.dumps(saved, ensure_ascii=False, indent=2))
            log("OK", f"{p.label}: 已恢复个性化设置（{len(saved)} 项，含主题/皮肤等）")
            return {"action": "created", "keys": len(saved)}
        except Exception as e:
            log("WARN", f"{p.label}: 恢复个性化设置失败: {e}")
            return {"action": "error", "keys": 0}
    merged = _deep_merge(saved, cur)
    if merged == cur and not force:
        return {"action": "unchanged", "keys": len(saved)}
    try:
        atomic_write_text(dst, json.dumps(merged, ensure_ascii=False, indent=2))
        log("OK", f"{p.label}: 已恢复个性化设置（{len(saved)} 项，含主题/皮肤等）")
        return {"action": "restored", "keys": len(saved)}
    except Exception as e:
        log("WARN", f"{p.label}: 恢复个性化设置失败: {e}")
        return {"action": "error", "keys": 0}


def sync_preferences_for_profile(p, log: LogFn = _noop, reason: str = "newer-wins") -> str:
    """Newer-wins reconciliation between the live preferences.json and the snapshot."""
    snap = load_snapshot(p.key)
    src = current_preferences_path(p)
    if snap is None:
        if src and capture_preferences(p, log=log, reason=reason):
            return "captured"
        return "none"
    if not src or not os.path.isfile(src):
        r = restore_preferences(p, log=log, reason=reason)
        return r.get("action", "none")
    try:
        mtime_live = os.path.getmtime(src)
    except OSError:
        mtime_live = 0.0
    saved_at = float(snap.get("saved_at") or 0.0)
    if mtime_live > saved_at + 1.0:
        return "captured" if capture_preferences(p, log=log, reason=reason) else "unchanged"
    if saved_at > mtime_live + 1.0:
        r = restore_preferences(p, log=log, reason=reason)
        return r.get("action", "unchanged")
    return "unchanged"


def capture_all_preferences(profiles: dict, log: LogFn = _noop, reason: str = "") -> list[str]:
    changed = []
    for k, p in profiles.items():
        try:
            if capture_preferences(p, log=log, reason=reason):
                changed.append(k)
        except Exception:
            pass
    return changed


def restore_all_preferences(profiles: dict, log: LogFn = _noop, reason: str = "") -> dict:
    out = {}
    for k, p in profiles.items():
        try:
            out[k] = restore_preferences(p, log=log, reason=reason).get("action", "none")
        except Exception:
            out[k] = "error"
    return out

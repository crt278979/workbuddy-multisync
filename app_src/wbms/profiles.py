"""Discovery of the installed WorkBuddy (CN) & WorkBuddy AI (intl) builds and 4 profiles."""
from __future__ import annotations

import json
import os
import sqlite3
import winreg
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from .paths import app_home_dir, list_workbuddy_processes, norm_cmp


@dataclass
class InstanceProfile:
    key: str
    label: str
    brand: str  # 'cn' | 'ai'
    kind: str  # 'original' | 'clone'
    exe_path: str
    work_dir: str  # directory containing exe/dlls
    config_dir: str
    user_data_dir: str
    auth_id: str
    scheme: str
    instance_number: str = ""

    @property
    def db_path(self) -> str:
        return os.path.join(self.config_dir, "workbuddy.db")

    @property
    def projects_dir(self) -> str:
        return os.path.join(self.config_dir, "projects")

    @property
    def skills_dir(self) -> str:
        return os.path.join(self.config_dir, "skills")

    @property
    def is_clone(self) -> bool:
        return self.kind == "clone"

    def to_dict(self) -> dict:
        return asdict(self)


def _read_uninstall_entries() -> list[dict]:
    out = []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            with winreg.OpenKey(hive, sub) as key:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, i)
                        i += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(key, name) as sk:
                            vals = {}
                            j = 0
                            while True:
                                try:
                                    vn, vv, _ = winreg.EnumValue(sk, j)
                                    vals[vn] = vv
                                    j += 1
                                except OSError:
                                    break
                            dn = str(vals.get("DisplayName", ""))
                            if "workbuddy" in dn.lower():
                                out.append(vals)
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _pick_versioned_exe(base_dir: str, app_exe_name: str) -> str | None:
    ver_root = os.path.join(base_dir, "versions")
    candidates = []
    if os.path.isdir(ver_root):
        for v in os.listdir(ver_root):
            exe = os.path.join(ver_root, v, app_exe_name)
            if os.path.isfile(exe) and os.path.isdir(os.path.join(ver_root, v, "resources")):
                candidates.append((v, exe))
    if not candidates:
        return None

    def ver_key(item):
        try:
            return tuple(int(x) for x in item[0].split("."))
        except ValueError:
            return (0, 0, 0)

    candidates.sort(key=ver_key, reverse=True)
    return os.path.normpath(candidates[0][1])


def detect_cn_exe() -> str:
    """Detect CN WorkBuddy exe. Since 5.13.2 CN uses versioned layout like AI
    (D:\\workbuddy\\versions\\<ver>\\WorkBuddy-app.exe); older 5.11.x is flat."""
    base_dir = None
    for vals in _read_uninstall_entries():
        dn = str(vals.get("DisplayName", ""))
        if "workbuddy ai" not in dn.lower():
            icon = str(vals.get("DisplayIcon", "")).strip('"').split(",")[0]
            if icon and os.path.exists(icon):
                base_dir = os.path.dirname(os.path.normpath(icon))
                break
            inst = str(vals.get("InstallLocation", "")).strip()
            if inst and os.path.isdir(inst):
                base_dir = inst
                break
    if not base_dir:
        for cand in (r"D:\workbuddy",):
            if os.path.isdir(cand):
                base_dir = cand
                break
    if base_dir:
        v = _pick_versioned_exe(base_dir, "WorkBuddy-app.exe")
        if v:
            return v
        flat = os.path.join(base_dir, "WorkBuddy.exe")
        if os.path.isfile(flat) and os.path.getsize(flat) > 5 * 1024 * 1024:
            # Only use flat exe directly when it's the real Electron binary (5.11.x),
            # not the small versioned-layout launcher stub.
            return os.path.normpath(flat)
        if os.path.isfile(flat):
            # launcher stub (5.13.2) will hand off to versions/<ver>/WorkBuddy-app.exe;
            # prefer versioned exe if available, else stub as last resort.
            v = _pick_versioned_exe(base_dir, "WorkBuddy-app.exe")
            if v:
                return v
            return os.path.normpath(flat)
    # fallback: running process
    for p in list_workbuddy_processes():
        nm = p.get("name", "").lower()
        if nm in ("workbuddy.exe", "workbuddy-app.exe") and p.get("exe") and "workbuddy-ai" not in p.get("exe", "").lower():
            return os.path.normpath(p["exe"])
    return r"D:\workbuddy\WorkBuddy.exe"


def detect_ai_app_exe() -> str:
    base_dir = None
    for vals in _read_uninstall_entries():
        dn = str(vals.get("DisplayName", "")).lower()
        if "workbuddy ai" in dn or "workbuddyai" in dn:
            icon = str(vals.get("DisplayIcon", "")).strip('"').split(",")[0]
            if icon and os.path.exists(icon):
                base_dir = os.path.dirname(os.path.normpath(icon))
                break
    if not base_dir:
        cand = r"D:\workbuddy-ai\WorkBuddyAI"
        if os.path.isdir(cand):
            base_dir = cand
    if base_dir:
        # Prefer versioned WorkBuddyAI-app.exe (newest version folder)
        v = _pick_versioned_exe(base_dir, "WorkBuddyAI-app.exe")
        if v:
            return v
        direct = os.path.join(base_dir, "WorkBuddyAI-app.exe")
        if os.path.isfile(direct):
            return os.path.normpath(direct)
        stub = os.path.join(base_dir, "WorkBuddyAI.exe")
        if os.path.isfile(stub):
            return os.path.normpath(stub)
    for p in list_workbuddy_processes():
        if p.get("name", "").lower() == "workbuddyai-app.exe" and p.get("exe"):
            return os.path.normpath(p["exe"])
    return r"D:\workbuddy-ai\WorkBuddyAI\versions\5.12.4\WorkBuddyAI-app.exe"


def build_profiles(home: Optional[str] = None) -> dict[str, InstanceProfile]:
    home = home or os.path.expanduser("~")
    cn_exe = detect_cn_exe()
    ai_exe = detect_ai_app_exe()
    local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    pub_auth = os.path.join(local_app, "CodeBuddyExtension", "Data", "Public", "auth")

    cn_main_cfg = os.path.join(home, ".workbuddy")
    cn_clone_cfg = os.path.join(home, ".workbuddy-2")
    ai_main_cfg = os.path.join(home, ".workbuddy-ai")
    ai_clone_cfg = os.path.join(home, ".workbuddy-ai-2")

    profs = {
        "cn-main": InstanceProfile(
            key="cn-main",
            label="国内原版",
            brand="cn",
            kind="original",
            exe_path=cn_exe,
            work_dir=os.path.dirname(cn_exe),
            config_dir=cn_main_cfg,
            user_data_dir=os.path.join(cn_main_cfg, "app"),
            auth_id="workbuddy-desktop",
            scheme="workbuddy",
        ),
        "cn-clone": InstanceProfile(
            key="cn-clone",
            label="国内分身",
            brand="cn",
            kind="clone",
            exe_path=cn_exe,
            work_dir=os.path.dirname(cn_exe),
            config_dir=cn_clone_cfg,
            user_data_dir=os.path.join(cn_clone_cfg, "app"),
            auth_id="workbuddy-desktop",
            scheme="workbuddy2",
            instance_number="2",
        ),
        "ai-main": InstanceProfile(
            key="ai-main",
            label="国际原版",
            brand="ai",
            kind="original",
            exe_path=ai_exe,
            work_dir=os.path.dirname(ai_exe),
            config_dir=ai_main_cfg,
            user_data_dir=os.path.join(ai_main_cfg, "app"),
            auth_id="workbuddy-desktop-ai",
            scheme="workbuddyai",
        ),
        "ai-clone": InstanceProfile(
            key="ai-clone",
            label="国际分身",
            brand="ai",
            kind="clone",
            exe_path=ai_exe,
            work_dir=os.path.dirname(ai_exe),
            config_dir=ai_clone_cfg,
            user_data_dir=os.path.join(ai_clone_cfg, "app"),
            auth_id="workbuddy-desktop-ai",
            scheme="workbuddyai2",
            instance_number="2",
        ),
    }
    # Keep pub_auth note in docstring; auth path computed by auth_info_path(profile)
    _ = pub_auth
    return profs


def legacy_auth_file_path(p: InstanceProfile) -> str:
    """Pre-5.13 global shared auth path (also used by 5.11.3)."""
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return os.path.join(local_app, "CodeBuddyExtension", "Data", "Public", "auth", f"{p.auth_id}.info")


def v2_auth_file_path(p: InstanceProfile) -> str:
    """Since 5.13.x: auth file lives inside each instance's configDir/auth/<authId>.info."""
    return os.path.join(p.config_dir, "auth", f"{p.auth_id}.info")


def auth_file_path(p: InstanceProfile) -> str:
    """Active auth file path for profile: v2 per-config path if present, else legacy global."""
    v2 = v2_auth_file_path(p)
    if os.path.isfile(v2) or os.path.isfile(v2 + ".logged-out") or os.path.isfile(v2 + ".migrated"):
        return v2
    return legacy_auth_file_path(p)


def get_uid(p: InstanceProfile) -> Optional[str]:
    """Current account uid for profile from account snapshot, else sessions table majority."""
    snap = os.path.join(p.config_dir, "storage", "skeleton", "account-snapshot.json")
    try:
        if os.path.isfile(snap):
            data = json.loads(open(snap, "r", encoding="utf-8").read() or "{}")
            primary = data.get("primary") or {}
            uid = str(primary.get("uid") or "").strip()
            if uid:
                return uid
    except Exception:
        pass
    try:
        if os.path.isfile(p.db_path):
            con = sqlite3.connect(f"file:{p.db_path}?mode=ro", uri=True, timeout=3)
            row = con.execute(
                "SELECT user_id, COUNT(*) c FROM sessions WHERE user_id IS NOT NULL AND user_id != '' "
                "GROUP BY user_id ORDER BY c DESC LIMIT 1"
            ).fetchone()
            con.close()
            if row:
                return str(row[0])
    except Exception:
        pass
    return None


def get_nickname(p: InstanceProfile) -> str:
    snap = os.path.join(p.config_dir, "storage", "skeleton", "account-snapshot.json")
    try:
        if os.path.isfile(snap):
            data = json.loads(open(snap, "r", encoding="utf-8").read() or "{}")
            primary = data.get("primary") or {}
            return str(primary.get("nickname") or "").strip()
    except Exception:
        pass
    return ""


def match_profile_for_process(p: InstanceProfile, procs: list[dict], profiles: dict[str, InstanceProfile]) -> list[int]:
    """Return main-process PIDs that belong to this exact profile."""
    exe_norm = norm_cmp(p.exe_path) if p.exe_path else ""
    cfg_ud = norm_cmp(p.user_data_dir)
    my_procs = []
    for pr in procs:
        if pr.get("user_data_dir") and norm_cmp(pr["user_data_dir"]) == cfg_ud:
            my_procs.append(pr["pid"])
            continue
        # Process without attributed user_data_dir (rare): match by exe path only if main
        pexe = norm_cmp(pr.get("exe") or "")
        if pexe and pexe == exe_norm and not pr.get("user_data_dir"):
            # Avoid double counting launcher stubs; count main Electron process
            my_procs.append(pr["pid"])
    # de-dup and filter alive
    return sorted(set(int(x) for x in my_procs))


def profiles_with_runtime(profiles: dict[str, InstanceProfile]) -> dict[str, dict]:
    procs = list_workbuddy_processes()
    out = {}
    for k, p in profiles.items():
        # For main processes with unattributed user_data_dir, only attribute to original if no better match
        pids = []
        for pr in procs:
            ud = pr.get("user_data_dir")
            if ud and norm_cmp(ud) == norm_cmp(p.user_data_dir):
                pids.append(pr["pid"])
        # If still no PIDs, main process may not show child --user-data-dir yet during startup:
        # check processes whose exe matches and cmdline has no --type= and no matching profile ud
        if not pids and p.kind == "original":
            known_ud_norms = {norm_cmp(x.user_data_dir) for x in profiles.values()}
            for pr in procs:
                ud = pr.get("user_data_dir")
                if ud and norm_cmp(ud) in known_ud_norms:
                    continue
                pexe = norm_cmp(pr.get("exe") or "")
                if pexe == norm_cmp(p.exe_path):
                    pids.append(pr["pid"])
        out[k] = {
            "running": bool(pids),
            "pids": sorted(set(int(x) for x in pids)),
            "uid": get_uid(p),
            "nickname": get_nickname(p),
            "db_exists": os.path.isfile(p.db_path),
            "exe_exists": os.path.isfile(p.exe_path),
        }
    return out


def load_user_config() -> dict:
    cfg_path = app_home_dir() / "config.json"
    defaults = {
        "cross_brand": True,           # 4-way sharing (user requested)
        "sync_skills": True,
        "sync_user_config": True,      # same-brand user config & identity files
        "cross_brand_identity": False, # also sync SOUL/USER.md across brands if enabled
        "auto_daemon": True,
        "sync_interval_sec": 20,
        "repair_missing_cwd": True,
        "auto_start_windows": False,
        "install_clones": True,
    }
    try:
        if cfg_path.is_file():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
    except Exception:
        pass
    return defaults


def save_user_config(cfg: dict) -> None:
    from .paths import atomic_write_text

    cfg_path = app_home_dir() / "config.json"
    atomic_write_text(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2))

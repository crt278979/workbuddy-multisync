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
    """Since 5.13.x (CN): auth file lives inside each instance's configDir/auth/<authId>.info."""
    return os.path.join(p.config_dir, "auth", f"{p.auth_id}.info")


def isolated_home_dir(p: InstanceProfile) -> Optional[str]:
    """AI 5.12.x keeps its credential at the shared per-user path
    `<home>/AppData/Local/CodeBuddyExtension/Data/Public/auth/<authId>.info`
    (resolved from os.homedir()), so two AI instances would always share one account.
    The AI clone therefore runs with its own isolated home directory (USERPROFILE/HOME),
    giving it an independent credential file while keeping its data dir unchanged."""
    if p.brand == "ai" and p.is_clone:
        return os.path.join(p.config_dir, "home")
    return None


def _ai_global_auth_file(auth_id: str) -> str:
    local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local, "CodeBuddyExtension", "Data", "Public", "auth", f"{auth_id}.info")


def _clone_home_auth_file(home: str, auth_id: str) -> str:
    return os.path.join(home, "AppData", "Local", "CodeBuddyExtension", "Data", "Public", "auth", f"{auth_id}.info")


def clone_auth_target_path(p: InstanceProfile) -> str:
    """Where a clone's credential must be written so that its client actually reads it."""
    home = isolated_home_dir(p)
    if home:
        return _clone_home_auth_file(home, p.auth_id)
    return v2_auth_file_path(p)


def clone_auth_settled(p: InstanceProfile) -> bool:
    """True if the clone already has its own login state (credential, logout marker, or
    was seeded before), meaning its account is independent from the same-brand original."""
    t = clone_auth_target_path(p)
    if os.path.isfile(t) or os.path.isfile(t + ".logged-out"):
        return True
    if p.brand == "cn" and os.path.isfile(v2_auth_file_path(p) + ".migrated"):
        return True
    home = isolated_home_dir(p)
    if home and os.path.isfile(os.path.join(home, ".wbms-home-ready")):
        return True
    return False


def ensure_clone_home(p: InstanceProfile) -> Optional[str]:
    """Prepare the AI clone's isolated home: its own AppData, plus junctions for the shared
    user folders (WorkBuddy workspace root, Downloads, Desktop, ...) so behaviour and files
    stay identical to the original."""
    home = isolated_home_dir(p)
    if not home:
        return None
    os.makedirs(os.path.join(home, "AppData", "Local"), exist_ok=True)
    os.makedirs(os.path.join(home, "AppData", "Roaming"), exist_ok=True)
    real_home = os.path.expanduser("~")
    for name in ("WorkBuddy", "WorkBuddy AI", "Downloads", "Desktop", "Documents", "Pictures", "Videos", "Music"):
        src = os.path.join(real_home, name)
        dst = os.path.join(home, name)
        if os.path.isdir(src) and not os.path.exists(dst):
            try:
                import _winapi

                _winapi.CreateJunction(src, dst)
            except Exception:
                pass
    return home


def auth_file_path(p: InstanceProfile) -> str:
    """The credential file the installed client actually reads/writes for this instance.

    - CN 5.13.x: per-config `<configDir>/auth/<authId>.info` (falls back to the legacy global
      path only for older builds that have neither the file nor a migration marker).
    - AI 5.12.x: global `<home>/AppData/Local/CodeBuddyExtension/Data/Public/auth/<authId>.info`
      (the AI clone's home is isolated, so its path is per-instance in practice).
    """
    if p.brand == "ai":
        home = isolated_home_dir(p)
        if home:
            return _clone_home_auth_file(home, p.auth_id)
        return _ai_global_auth_file(p.auth_id)
    v2 = v2_auth_file_path(p)
    if os.path.isfile(v2) or os.path.isfile(v2 + ".logged-out") or os.path.isfile(v2 + ".migrated"):
        return v2
    return legacy_auth_file_path(p)


_UID_CACHE: dict[str, tuple[float, int, str]] = {}


def _uid_from_auth_file(af: str) -> Optional[str]:
    """Read account.uid from a 5.13.x `.info` credential JSON (cached by mtime/size)."""
    try:
        st = os.stat(af)
    except OSError:
        return None
    cached = _UID_CACHE.get(af)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2] or None
    uid = ""
    try:
        with open(af, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            acc = data.get("account")
            if isinstance(acc, dict):
                uid = str(acc.get("uid") or "").strip()
    except Exception:
        uid = ""
    _UID_CACHE[af] = (st.st_mtime, st.st_size, uid)
    return uid or None


def get_uid(p: InstanceProfile) -> Optional[str]:
    """Current account uid for profile.

    Order of truth (per-instance, so two same-brand instances may differ):
      1. its own credential file (`<configDir>/auth/<authId>.info`) — authoritative;
         a `.logged-out` marker means "not logged in" (returns None);
      2. `storage/skeleton/account-snapshot.json`;
      3. majority of the sessions table (legacy / synthetic data).
    """
    v2 = v2_auth_file_path(p)
    af = auth_file_path(p)
    if os.path.isfile(af + ".logged-out") or os.path.isfile(v2 + ".logged-out"):
        return None
    if os.path.isfile(af) and os.path.getsize(af) > 0:
        uid = _uid_from_auth_file(af)
        if uid:
            return uid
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
        # "manual" (default): sync only when the user clicks the sync button / CLI --sync-now
        #   (or explicitly launches/prepares an instance). "auto": periodic + on process events.
        "sync_mode": "manual",
        "repair_missing_cwd": True,
        # User rule (v1.3): conversations whose recorded working directory no longer exists
        # are deleted across all instances instead of being repaired to a fake folder.
        "delete_missing_cwd": True,
        # Same-brand original + clone both logged into the same account -> auto-close the clone.
        "dedupe_same_account": True,
        # Persist per-instance personalisation (theme/skin/preferences.json) across restarts
        # and account switches.
        "persist_preferences": True,
        # Register every existing project folder in each instance's `workspaces` table so
        # synced sessions are visible in the workspace list (fixes "只显示一部分").
        "sync_workspaces": True,
        # Reset EdgeSync cloud mappings that still point to another account so the client
        # re-uploads the full, latest conversation under the current account.
        "sync_cloud_mapping": True,
        "auto_start_windows": False,
        "install_clones": True,
        # "independent": each instance keeps its own login account (original stays on the old
        # account when a clone logs into a new one); accounts are saved in the account vault.
        # "follow": legacy behaviour — newest credential is mirrored to the same-brand original.
        "auth_mode": "independent",
        # Incremental sync & backup: skip re-merging / re-backing-up unchanged sessions.
        "incremental_sync": True,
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

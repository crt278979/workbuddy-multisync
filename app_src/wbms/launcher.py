"""Launch / close WorkBuddy profiles with official multi-instance env isolation."""
from __future__ import annotations

import os
import subprocess
import time
from typing import Callable, Optional

from .paths import close_process_tree_gracefully, list_workbuddy_processes, norm_cmp
from .profiles import InstanceProfile, ensure_clone_home, profiles_with_runtime

LogFn = Callable[[str, str], None]

CLONE_DEBUG_PORTS = {"cn-clone": 19321, "ai-clone": 19322}


def _noop(level: str, msg: str) -> None:
    pass


def clean_inherited_workbuddy_env(env: dict) -> dict:
    for k in (
        "WORKBUDDY_CONFIG_DIR",
        "CODEBUDDY_CONFIG_DIR",
        "WORKBUDDY_USER_DATA_DIR",
        "WORKBUDDY_INSTANCE_NUMBER",
        "WORKBUDDY_DEEPLINK_SCHEMES",
        "WORKBUDDY_DEEPLINK_SCHEME",
        "WORKBUDDY_APP_NAME",
        "WORKBUDDY_FORCE_NO_INSTANCE_NUMBER",
        "ELECTRON_RUN_AS_NODE",
        "ELECTRON_RENDERER_URL",
    ):
        env.pop(k, None)
    return env


def build_launch_spec(
    p: InstanceProfile,
    debug_port: Optional[int] = None,
) -> tuple[list[str], dict, str]:
    """Return (argv, env, cwd) for launching profile p."""
    env = clean_inherited_workbuddy_env(dict(os.environ))
    cwd = p.work_dir if os.path.isdir(p.work_dir) else os.path.dirname(p.exe_path)
    argv = [p.exe_path]
    if p.is_clone:
        # Official env vars verified in app.asar:
        # WORKBUDDY_CONFIG_DIR / CODEBUDDY_CONFIG_DIR -> config root
        # WORKBUDDY_USER_DATA_DIR -> Electron userData (different dir => separate singleton lock)
        # WORKBUDDY_INSTANCE_NUMBER -> native window/app name suffix "[2]" & instance behavior
        # WORKBUDDY_DEEPLINK_SCHEMES -> unique scheme so clone never hijacks workbuddy:// links
        env["WORKBUDDY_CONFIG_DIR"] = p.config_dir
        env["CODEBUDDY_CONFIG_DIR"] = p.config_dir
        env["WORKBUDDY_USER_DATA_DIR"] = p.user_data_dir
        env["WORKBUDDY_INSTANCE_NUMBER"] = p.instance_number or "2"
        env["WORKBUDDY_DEEPLINK_SCHEMES"] = p.scheme
        argv.append(f"--user-data-dir={p.user_data_dir}")
        # AI 5.12.x stores its credential under <homedir>/AppData/Local/CodeBuddyExtension/...,
        # so the AI clone gets its own isolated home (USERPROFILE/HOME) to keep its own account.
        clone_home = ensure_clone_home(p)
        if clone_home:
            env["USERPROFILE"] = clone_home
            env["HOME"] = clone_home
        port = debug_port if debug_port is not None else CLONE_DEBUG_PORTS.get(p.key)
        if port:
            argv.append(f"--remote-debugging-port={int(port)}")
    else:
        # Original: if it is already running we just focus/ignore; when launching fresh
        # keep native env (no overrides) so it behaves exactly like its own shortcut.
        pass
    return argv, env, cwd


def spawn_profile(
    p: InstanceProfile,
    debug_port: Optional[int] = None,
) -> subprocess.Popen:
    argv, env, cwd = build_launch_spec(p, debug_port=debug_port)
    if not os.path.isfile(p.exe_path):
        raise FileNotFoundError(f"找不到可执行文件: {p.exe_path}")
    creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
    return proc


def get_profile_pids(p: InstanceProfile) -> list[int]:
    procs = list_workbuddy_processes()
    pids = []
    target_ud = norm_cmp(p.user_data_dir)
    for pr in procs:
        ud = pr.get("user_data_dir")
        if ud and norm_cmp(ud) == target_ud:
            pids.append(pr["pid"])
    if not pids and not p.is_clone:
        # Original may not expose --user-data-dir on its own cmdline until children spawn;
        # match main process by exe path when no other profile claims it
        known = {norm_cmp(x) for x in (target_ud,)}
        for pr in procs:
            ud = pr.get("user_data_dir")
            if ud and norm_cmp(ud) not in known:
                continue
            if ud is None and norm_cmp(pr.get("exe") or "") == norm_cmp(p.exe_path):
                pids.append(pr["pid"])
    return sorted(set(int(x) for x in pids))


def launch_with_sync(
    engine,
    profile_key: str,
    log: LogFn = _noop,
    config: Optional[dict] = None,
) -> dict:
    """Ensure clone ready, run pre-launch sync, then launch the profile."""
    p = engine.profiles[profile_key]
    cfg = config or engine.config
    runtime = profiles_with_runtime(engine.profiles)
    if runtime.get(profile_key, {}).get("running"):
        return {"ok": True, "already_running": True, "pids": runtime[profile_key]["pids"], "profile": profile_key}

    if p.is_clone:
        res = engine.ensure_clone_ready(profile_key, runtime=runtime)
    else:
        res = {"sync": engine.sync_all(reason=f"启动{p.label}前同步", force_full=False, runtime=runtime)}

    proc = spawn_profile(p)
    log("OK", f"已启动 {p.label}（PID {proc.pid}，独立数据目录 {p.config_dir}）")
    return {"ok": True, "already_running": False, "pid": proc.pid, "profile": profile_key, "prep": res}


def close_profile(engine, profile_key: str, log: LogFn = _noop, wait_s: float = 8.0) -> bool:
    p = engine.profiles[profile_key]
    pids = get_profile_pids(p)
    if not pids:
        return True
    log("INFO", f"正在温和关闭 {p.label}（PIDs: {', '.join(map(str, pids))}）…")
    ok = close_process_tree_gracefully(pids, timeout_s=wait_s)
    if ok:
        log("OK", f"{p.label} 已关闭")
    else:
        log("WARN", f"{p.label} 未能完全关闭（可能仍在保存或最小化到托盘），请手动退出后重试")
    return ok

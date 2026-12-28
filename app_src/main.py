"""WorkBuddy 分身同步管家 - entry point (GUI / --launch / --sync-now / --verify)."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time

# Ensure package import works both from source and PyInstaller bundle
_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from wbms import APP_DISPLAY_NAME, __version__


def _dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _acquire_guard_mutex(name: str):
    """Return handle if this is the first guard instance, else None."""
    k32 = ctypes.windll.kernel32
    h = k32.CreateMutexW(None, False, name)
    if not h:
        return None
    if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle(h)
        return None
    return h


def cmd_sync_now(since_days=None, session_ids=None) -> int:
    from wbms.sync_engine import SyncEngine

    engine = SyncEngine()
    since_ts = None
    if since_days is not None:
        since_ts = int((time.time() - float(since_days) * 86400) * 1000)
    only = [session_ids] if session_ids else None
    if since_ts is not None or only:
        rep = engine.sync_all(reason="命令行筛选同步", force_full=True, since_ts=since_ts, only_session_ids=only)
    else:
        rep = engine.sync_all(reason="命令行全量同步", force_full=True)
    print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    return 0 if not rep.get("errors") else 1


def cmd_verify() -> int:
    from wbms.health import audit_profile
    from wbms.sync_engine import SyncEngine

    engine = SyncEngine()
    total = 0
    for k, p in engine.profiles.items():
        aud = audit_profile(engine, p)
        total += len(aud.get("issues") or [])
        print(f"[{p.label}] db_ok={aud['db_ok']} sessions={aud['sessions_total']} healthy={aud['healthy']} issues={len(aud.get('issues') or [])} summary={aud.get('summary')}")
        for iss in aud.get("issues") or []:
            print(f"   - {str(iss.get('title'))[:32]} | {iss['codes']} | {str(iss.get('detail'))[:160]}")
    return 0 if total == 0 else 2


def cmd_accounts() -> int:
    from wbms.accounts import list_accounts, usage_map
    from wbms.profiles import build_profiles

    profiles = build_profiles()
    usage = usage_map(profiles)
    accs = list_accounts()
    if not accs:
        print("账号库为空：请先在任一实例登录一次账号（登录后会自动收录）。")
        return 0
    for m in accs:
        brand = m.get("brand")
        uid = m.get("uid") or ""
        used = "、".join(profiles[k].label for k in usage.get(uid, []))
        upd = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(m.get("updated_at") or 0) / 1000))
        print(
            f"[{'国内' if brand == 'cn' else '国际'}] {m.get('nickname') or '(未命名)'}  UID {uid}  "
            f"{'使用中: ' + used if used else '未使用'}  auth={str(m.get('auth_sha256') or '')[:10]}  updated={upd}"
        )
    return 0


def cmd_switch_account(profile_key: str, uid: str) -> int:
    from wbms.accounts import AccountError, apply_account, list_accounts
    from wbms.launcher import close_profile, get_profile_pids
    from wbms.sync_engine import SyncEngine

    engine = SyncEngine()
    if profile_key not in engine.profiles:
        print("未知实例:", profile_key, "｜可选:", ", ".join(engine.profiles.keys()))
        return 2
    p = engine.profiles[profile_key]
    accs = list_accounts(p.brand)
    match = [m for m in accs if m.get("uid") == uid or (m.get("uid") or "").startswith(uid)]
    if not match:
        print(f"账号库中没有匹配的账号: {uid}（用 --accounts 查看已保存账号）")
        return 2
    if len(match) > 1:
        print("UID 前缀匹配到多个账号，请提供完整 UID")
        return 2
    target_uid = match[0]["uid"]
    if get_profile_pids(p):
        print(f"正在关闭 {p.label} 以切换账号…")
        if not close_profile(engine, profile_key, log=lambda lv, m: print(f"[{lv}] {m}")):
            print("关闭失败，已取消切换")
            return 1
        time.sleep(1.0)
    try:
        res = apply_account(p, target_uid, backup_root=engine.backups_root, log=lambda lv, m: print(f"[{lv}] {m}"))
    except AccountError as e:
        print("切换失败:", e)
        return 1
    print(f"OK: {res['profile']} -> {res['nickname'] or target_uid[:8]} ({target_uid})")
    return 0


def cmd_prepare_clones() -> int:
    from wbms.sync_engine import SyncEngine

    engine = SyncEngine()
    rt = {k: {"running": False} for k in engine.profiles}
    for k in ("cn-clone", "ai-clone"):
        engine.ensure_clone_ready(k, runtime=rt)
        print(f"[OK] {engine.profiles[k].label} 环境已准备: {engine.profiles[k].config_dir}")
    return 0


def cmd_launch(brand: str, do_sync: bool = True) -> int:
    from wbms.gui import run_tray_guard
    from wbms.launcher import launch_profile, spawn_profile
    from wbms.profiles import profiles_with_runtime
    from wbms.sync_engine import SyncEngine

    clone_key = f"{brand}-clone"
    engine = SyncEngine()
    guard_name = f"Local\\WBMS_Guard_{clone_key}"
    guard_handle = _acquire_guard_mutex(guard_name)
    if guard_handle is None:
        # Guard already running: just ensure synced (if requested) and make sure clone is running
        engine.log("INFO", f"检测到已有 {engine.profiles[clone_key].label} 同步守护在运行，执行同步并检查进程")
        rt = profiles_with_runtime(engine.profiles)
        if not rt.get(clone_key, {}).get("running"):
            if do_sync:
                engine.sync_all(reason="启动前同步(已有守护)", force_full=True, runtime=rt)
            try:
                spawn_profile(engine.profiles[clone_key])
            except Exception as e:
                engine.log("ERROR", f"启动失败: {e}")
        elif do_sync:
            engine.sync_all(reason="手动同步(已有守护)", force_full=False, runtime=rt)
        return 0

    # First guard instance: optional pre-launch sync + launch clone, then tray guard loop
    try:
        res = launch_profile(engine, clone_key, log=lambda lv, m: None, config=engine.config, do_sync=do_sync)
        if res.get("conflict"):
            engine.log("WARN", res.get("message") or "同账号重复登录，已自动关闭分身")
            print(res.get("message") or "")
            return 3
    except Exception as e:
        engine.log("ERROR", f"启动 {clone_key} 失败: {e}")
        return 1
    run_tray_guard(engine, engine.config, clone_key=clone_key)
    return 0


def cmd_tray_only() -> int:
    from wbms.gui import run_tray_guard
    from wbms.sync_engine import SyncEngine

    guard_handle = _acquire_guard_mutex("Local\\WBMS_Guard_manager")
    if guard_handle is None:
        return 0
    engine = SyncEngine()
    run_tray_guard(engine, engine.config, clone_key=None)
    return 0


def cmd_refresh_clone(brand: str) -> int:
    from wbms.cdp import reload_profile_window
    from wbms.launcher import CLONE_DEBUG_PORTS

    key = f"{brand}-clone"
    ok, msg = reload_profile_window(CLONE_DEBUG_PORTS[key])
    print(("OK: " if ok else "FAIL: ") + msg)
    return 0 if ok else 1


def main(argv=None) -> int:
    _dpi_aware()
    # Never crash on a non-UTF-8 console (e.g. cp1252 runners); windowed exe has no stdout.
    for _s in (sys.stdout, sys.stderr):
        if _s is not None and hasattr(_s, "reconfigure"):
            try:
                _s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(prog="WorkBuddyMultiSync", add_help=True)
    ap.add_argument("--launch", choices=["cn", "ai"], help="启动对应分身（先同步，再启动，并常驻托盘同步守护）")
    ap.add_argument("--launch-nosync", choices=["cn", "ai"], help="启动对应分身（不先同步，直接用现有数据启动）")
    ap.add_argument("--sync-now", action="store_true", help="执行一次全量同步后退出")
    ap.add_argument("--sync-since-days", type=float, metavar="N", help="仅同步最近 N 天内有更新的会话（配合 --sync-now 使用）")
    ap.add_argument("--sync-session", metavar="SID", help="仅同步指定会话 ID（配合 --sync-now 使用）")
    ap.add_argument("--verify", action="store_true", help="对 4 个实例做只读体检并输出结果")
    ap.add_argument("--prepare-clones", action="store_true", help="初始化/修复两个分身环境")
    ap.add_argument("--tray-only", action="store_true", help="仅启动后台同步守护托盘（开机自启用）")
    ap.add_argument("--refresh-clone", choices=["cn", "ai"], help="刷新运行中的分身窗口界面")
    ap.add_argument("--accounts", action="store_true", help="列出账号库中已保存的账号及其正在使用的实例")
    ap.add_argument("--switch-account", nargs=2, metavar=("PROFILE", "UID"), help="把某实例（cn-main/cn-clone/ai-main/ai-clone）切换到账号库中的指定账号")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args(argv)
    if args.version:
        print(f"{APP_DISPLAY_NAME} v{__version__}")
        return 0
    if args.accounts:
        return cmd_accounts()
    if args.switch_account:
        return cmd_switch_account(args.switch_account[0], args.switch_account[1])
    if args.sync_now or args.sync_since_days is not None or args.sync_session:
        return cmd_sync_now(since_days=args.sync_since_days, session_ids=args.sync_session)
    if args.verify:
        return cmd_verify()
    if args.prepare_clones:
        return cmd_prepare_clones()
    if args.launch:
        return cmd_launch(args.launch, do_sync=True)
    if args.launch_nosync:
        return cmd_launch(args.launch_nosync, do_sync=False)
    if args.refresh_clone:
        return cmd_refresh_clone(args.refresh_clone)
    if args.tray_only:
        return cmd_tray_only()

    from wbms.gui import App

    App().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Real end-to-end test: initialize & launch real clones, verify login persistence & synced UI.

Runs against real profiles (~/.workbuddy-2, ~/.workbuddy-ai-2) which are NEW clone dirs;
every write to live originals goes through the engine's transactional sync with automatic backups.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app_src"))
# Console-independent output (GitHub Actions runners default to cp1252)
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

from wbms.cdp import evaluate_in_page, list_targets, reload_profile_window
from wbms.daemon import runtime_from_processes
from wbms.launcher import CLONE_DEBUG_PORTS, close_profile, launch_with_sync
from wbms.paths import list_workbuddy_processes
from wbms.profiles import build_profiles, get_nickname, profiles_with_runtime
from wbms.sync_engine import SyncEngine

REPORT = {}


def log(lv, msg):
    print(f"[{lv}] {msg}", flush=True)


def newest_log_text(cfg_dir: str) -> str:
    logs_root = Path(cfg_dir) / "logs"
    if not logs_root.is_dir():
        return ""
    files = []
    for r, d, fs in os.walk(logs_root):
        for f in fs:
            if f.endswith(".log"):
                fp = os.path.join(r, f)
                try:
                    files.append((os.path.getmtime(fp), fp))
                except OSError:
                    pass
    if not files:
        return ""
    files.sort(reverse=True)
    return open(files[0][1], encoding="utf-8", errors="ignore").read()


def wait_for(fn, timeout=60, interval=2, desc=""):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(interval)
    return None


def test_clone(engine: SyncEngine, clone_key: str):
    p = engine.profiles[clone_key]
    orig = engine.profiles[f"{p.brand}-main"]
    print(f"\n==================== E2E: {p.label} ({clone_key}) ====================", flush=True)
    rt = profiles_with_runtime(engine.profiles)
    print("before launch running:", {k: v["running"] for k, v in rt.items()}, flush=True)

    # 1. prepare + launch
    res = launch_with_sync(engine, clone_key, log=log, config=engine.config)
    print("launch result:", {k: v for k, v in res.items() if k != "prep"}, flush=True)
    REPORT[clone_key] = {"launch": {k: v for k, v in res.items() if k != "prep"}}

    # 2. wait for process to appear with clone user_data_dir
    def clone_running():
        procs = list_workbuddy_processes()
        r = runtime_from_processes(engine.profiles, procs)
        return r.get(clone_key, {}).get("running") and r[clone_key].get("pids")

    pids = wait_for(clone_running, timeout=40, interval=2)
    print("clone pids:", pids, flush=True)
    assert pids, "clone process did not appear!"
    REPORT[clone_key]["pids"] = pids

    # 3. wait for auth restored log (login persistence proof)
    uid_expected = (profiles_with_runtime(engine.profiles).get(clone_key) or {}).get("uid")
    print("expected uid:", uid_expected, flush=True)

    def auth_logged():
        txt = newest_log_text(p.config_dir)
        try:
            roaming = os.path.expanduser(r"~\AppData\Roaming\WorkBuddy\logs\main.log")
            if os.path.isfile(roaming):
                txt += "\n" + open(roaming, encoding="utf-8", errors="ignore").read()[-40000:]
        except Exception:
            pass
        if "Restored auth session from file, userId:" in txt or ("AuthDoInitProbe" in txt and "hasSession=true" in txt):
            return txt
        return None

    txt = wait_for(auth_logged, timeout=45, interval=2)
    auth_ok = False
    if txt:
        for line in txt.splitlines():
            if "Restored auth session from file, userId:" in line or ("AuthDoInitProbe" in line and ("uid=" in line or "hasSession" in line)):
                print("  AUTHLOG:", line[:220], flush=True)
        auth_ok = ("Restored auth session from file, userId:" in txt and (uid_expected or "")[:8] in txt) or (
            "hasSession=true" in txt and (uid_expected or "")[:8] in txt
        )
    else:
        t2 = newest_log_text(p.config_dir)
        print("  (no auth log match; log tail):", t2[-1200:], flush=True)
    REPORT[clone_key]["auth_restored_in_log"] = bool(auth_ok)
    print("auth restored in log:", auth_ok, flush=True)

    # 4. wait for CDP debug port & evaluate page content
    port = CLONE_DEBUG_PORTS.get(clone_key)
    time.sleep(8)

    def cdp_ready():
        ts = list_targets(port)
        return ts if ts else None

    targets = wait_for(cdp_ready, timeout=40, interval=2)
    print("CDP targets:", [(t.get("type"), (t.get("title") or "")[:30], (t.get("url") or "")[:60]) for t in (targets or [])], flush=True)
    REPORT[clone_key]["cdp_targets"] = [(t.get("type"), t.get("title"), t.get("url")) for t in (targets or [])]
    if targets:
        time.sleep(6)
        ok, title = evaluate_in_page(port, "document.title")
        ok2, text = evaluate_in_page(port, "document.body ? document.body.innerText.slice(0, 6000) : ''")
        print("page title:", title, flush=True)
        print("page text sample:", (str(text)[:600] if text else "<empty>").replace("\n", " | "), flush=True)
        REPORT[clone_key]["page_title"] = title
        REPORT[clone_key]["page_text_sample"] = (str(text)[:1500] if text else "")
        if text:
            # Check the logged-in nickname and the newest synced session titles are visible in the
            # real window. Expectations are derived from this machine's own data (nothing hardcoded).
            checks = {}
            nick = get_nickname(p)
            if nick:
                checks[f"nickname:{nick}"] = nick in str(text)
            try:
                con = sqlite3.connect(f"file:{p.db_path}?mode=ro", uri=True)
                titles = [
                    r[0]
                    for r in con.execute(
                        "SELECT COALESCE(NULLIF(custom_title,''), title) FROM sessions "
                        "WHERE deleted_at IS NULL AND title IS NOT NULL ORDER BY updated_at DESC LIMIT 6"
                    )
                ]
                con.close()
            except Exception:
                titles = []
            for t in titles:
                if t and len(str(t)) >= 2:
                    checks[f"session:{t}"] = str(t) in str(text)
            REPORT[clone_key]["ui_checks"] = checks
            print("UI text checks:", checks, flush=True)

    # 5. graceful close & post-exit sync
    closed = close_profile(engine, clone_key, log=log)
    print("closed:", closed, flush=True)
    REPORT[clone_key]["closed_gracefully"] = closed
    time.sleep(2)
    rep = engine.sync_all(reason=f"{p.label}退出后回写同步", force_full=False)
    REPORT[clone_key]["post_exit_sync_written"] = rep.get("sessions", {}).get("sessions_written")
    print("post-exit sync written:", REPORT[clone_key]["post_exit_sync_written"], flush=True)


def main():
    which = sys.argv[1:] or ["cn", "ai"]
    engine = SyncEngine(log_cb=log)
    for w in which:
        try:
            test_clone(engine, f"{w}-clone")
        except Exception as e:
            print(f"E2E FAILED for {w}: {e}", flush=True)
            REPORT[f"{w}-clone"] = {"error": str(e)}
            # best-effort close
            try:
                close_profile(engine, f"{w}-clone", log=log)
            except Exception:
                pass
    out = ROOT / "tests" / "e2e_report.json"
    out.write_text(json.dumps(REPORT, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("\nE2E report saved:", out, flush=True)


if __name__ == "__main__":
    main()

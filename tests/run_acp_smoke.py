"""Experiment: drive the bundled ACP worker (codebuddy-lite-wb.mjs) against a COPY of a real
profile and check whether session/load replays the full history.

Result on the machines tested: the standalone CLI resolves a different custom auth id and
has no access to Electron's `electron.workbuddyStorage`, so `session/load` fails with
"Authentication required". This script is kept as a reproducible research artifact — the
shipped product verifies continuation through the real Electron clone instead
(see tests/test_e2e_clone.py).

Usage:
    python tests/run_acp_smoke.py [session_id]

Env overrides:
    WBMS_CN_HOME   config dir of CN WorkBuddy (default ~/.workbuddy)
    WBMS_NODE_EXE  node/electron binary to run the CLI with (default: auto-detect)
    WBMS_CLI_MJS   path to codebuddy-lite-wb.mjs (default: auto-detect under CN install)
"""
import glob
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app_src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wbms.db_util import integrity_check, snapshot_db  # noqa: E402
from wbms.paths import workspace_key_candidates  # noqa: E402
from wbms.profiles import build_profiles  # noqa: E402
from acp_probe import AcpClient, summarize_replay  # noqa: E402


def _pick_node(home: Path) -> str:
    env = os.environ.get("WBMS_NODE_EXE")
    if env and os.path.isfile(env):
        return env
    cands = sorted(glob.glob(str(home / ".workbuddy" / "binaries" / "node" / "versions" / "*" / "node.exe")), reverse=True)
    if cands:
        return cands[0]
    raise SystemExit("node.exe not found; set WBMS_NODE_EXE")


def _pick_cli() -> str:
    env = os.environ.get("WBMS_CLI_MJS")
    if env and os.path.isfile(env):
        return env
    profiles = build_profiles()
    cn_exe = profiles["cn-main"].exe_path
    bases = [os.path.dirname(cn_exe)]
    base = os.path.dirname(cn_exe)
    if os.path.basename(base).startswith("versions"):
        bases.append(os.path.dirname(base))
    for b in bases:
        for p in glob.glob(os.path.join(b, "resources", "app.asar.unpacked", "cli", "dist", "codebuddy-lite-wb.mjs")):
            return p
    raise SystemExit("codebuddy-lite-wb.mjs not found; set WBMS_CLI_MJS")


def main():
    home = Path.home()
    src_cfg = Path(os.environ.get("WBMS_CN_HOME") or (home / ".workbuddy"))
    if not (src_cfg / "workbuddy.db").is_file():
        print("No CN WorkBuddy database found at", src_cfg, "- nothing to probe.")
        return 0

    # Pick a session that has a transcript on disk
    con = sqlite3.connect(f"file:{src_cfg / 'workbuddy.db'}?mode=ro", uri=True)
    rows = con.execute("SELECT id, cwd, title FROM sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC").fetchall()
    con.close()
    sid = sys.argv[1] if len(sys.argv) > 1 else None
    chosen = None
    for s_id, cwd, title in rows:
        if sid and s_id != sid:
            continue
        for key in workspace_key_candidates(cwd or ""):
            if (src_cfg / "projects" / key / f"{s_id}.jsonl").is_file():
                chosen = (s_id, cwd, title, key)
                break
        if chosen:
            break
    if not chosen:
        print("No session transcript found to probe.")
        return 0
    sid, cwd, title, proj_key = chosen
    print("probing session:", sid, "|", title, "|", cwd)

    tmp = Path(tempfile.mkdtemp(prefix="wbms_acp_smoke_"))
    cfg = tmp / "cfg"
    cfg.mkdir(parents=True)
    try:
        shutil.copy2(src_cfg / "keyblob", cfg / "keyblob")
        for fn in ("device-id", "device-id.machine", "login-device-nonce", "app/app-config.json", "storage/skeleton/account-snapshot.json"):
            s = src_cfg / fn
            if s.is_file():
                d = cfg / fn
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, d)
        snapshot_db(str(src_cfg / "workbuddy.db"), str(cfg / "workbuddy.db"))
        print("snapshot integrity:", integrity_check(str(cfg / "workbuddy.db")))

        src_proj = src_cfg / "projects" / proj_key
        dst_proj = cfg / "projects" / proj_key
        dst_proj.mkdir(parents=True, exist_ok=True)
        for f in src_proj.iterdir():
            if f.name.startswith(sid):
                if f.is_dir():
                    shutil.copytree(f, dst_proj / f.name, dirs_exist_ok=True)
                else:
                    shutil.copy2(f, dst_proj / f.name)
        print("copied transcript from", src_proj)

        ls_src = src_cfg / "local_storage"
        if ls_src.is_dir():
            shutil.copytree(ls_src, cfg / "local_storage", dirs_exist_ok=True)

        exe = _pick_node(home)
        cli = _pick_cli()
        env = dict(os.environ)
        env.update(
            {
                "ELECTRON_RUN_AS_NODE": "1",
                "CODEBUDDY_DISABLE_IDE": "1",
                "CODEBUDDY_FORCE_LITE_WB_BUNDLE": "1",
                "SERVER__PORT": "0",
                "SERVER__HOST": "127.0.0.1",
                "CODEBUDDY_SESSION_HISTORY_CLEANUP": "0",
                "CODEBUDDY_DISABLE_SESSION_HISTORY_CLEANUP": "1",
                "WORKBUDDY_CONFIG_DIR": str(cfg),
                "CODEBUDDY_CONFIG_DIR": str(cfg),
                "WORKBUDDY_USER_DATA_DIR": str(cfg / "app"),
            }
        )
        env.pop("NODE_OPTIONS", None)
        cmd = [exe, "--disable-warning=ExperimentalWarning", cli, "--serve", "--acp", "--port", "0", "--host", "127.0.0.1", "--auth", "none"]
        print("spawning ACP worker...")
        client = AcpClient(cmd, env, cwd, timeout=90)
        try:
            init_res = client.initialize()
            print("initialize OK, serverInfo:", init_res.get("serverInfo"))
            resp, notifs = client.request(
                "session/load",
                {"sessionId": sid, "cwd": cwd, "mcpServers": [], "_meta": {"codebuddy.ai/suppressReplay": False}},
                timeout=90,
            )
            print("session/load error?", resp.get("error"))
            res = resp.get("result") or {}
            models = res.get("models") or {}
            print("currentModelId:", models.get("currentModelId"))
            summ = summarize_replay(notifs)
            print("replay counts:", summ["counts"])
            print("tool_call_count:", summ["tool_call_count"], "assistant_text_total_len:", summ["assistant_text_total_len"])
            print("user texts count:", len(summ["user_chunk_texts"]))
            for t in summ["user_chunk_texts"][:5]:
                print("  USER CHUNK:", repr(t[:120]))
        finally:
            client.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

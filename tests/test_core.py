"""Live-data tests against COPIES of the real profiles on this machine.

Requires real WorkBuddy data (~/.workbuddy and/or ~/.workbuddy-ai). If the profiles are not
present the tests print SKIP and exit 0. Live originals are never written: every sync runs on
temp copies. Nothing here is needed to understand the product — see tests/test_synthetic.py
for the self-contained suite that runs anywhere.

Run:
    python tests/test_core.py

Env overrides:
    WBMS_CN_HOME   CN config dir   (default ~/.workbuddy)
    WBMS_AI_HOME   AI config dir   (default ~/.workbuddy-ai)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app_src"))
# Console-independent output (GitHub Actions runners default to cp1252)
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

from wbms.db_util import integrity_check, snapshot_db  # noqa: E402
from wbms.health import audit_profile, repair_profile  # noqa: E402
from wbms.jsonl_merge import merge_transcripts, parse_jsonl_text, validate_transcript_text  # noqa: E402
from wbms.model_map import load_model_catalog  # noqa: E402
from wbms.paths import sha256_file, workspace_key_candidates  # noqa: E402
from wbms.profiles import InstanceProfile, build_profiles, get_uid  # noqa: E402
from wbms.sync_engine import SyncEngine  # noqa: E402

HOME = Path.home()
CN_REAL = Path(os.environ.get("WBMS_CN_HOME") or (HOME / ".workbuddy"))
AI_REAL = Path(os.environ.get("WBMS_AI_HOME") or (HOME / ".workbuddy-ai"))


def log(level, msg):
    print(f"  [{level}] {msg}", flush=True)


# ---------------------------------------------------------------------------------------------
# Discovery helpers (no hardcoded session ids / paths)
# ---------------------------------------------------------------------------------------------
def _iter_transcripts(cfg: Path):
    pdir = cfg / "projects"
    if not pdir.is_dir():
        return
    for sub in sorted(pdir.iterdir()):
        if not sub.is_dir():
            continue
        for f in sorted(sub.iterdir()):
            if f.is_file() and f.suffix == ".jsonl" and f.stat().st_size > 0:
                yield f


def _db_row(cfg: Path, sid: str):
    con = sqlite3.connect(f"file:{cfg / 'workbuddy.db'}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def _count_real_user_turns(text: str) -> int:
    n = 0
    for line in text.splitlines():
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") == "message" and o.get("role") == "user":
            pd = o.get("providerData") or {}
            if pd.get("skipRun") or pd.get("isMeta") or pd.get("isCompactInternal") or pd.get("compactType"):
                continue
            n += 1
    return n


def _find_session_with_turns(cfg: Path, min_turns: int = 2):
    """Return (sid, cwd, path, text) for a real transcript with >= min_turns user turns."""
    best = None
    for fp in _iter_transcripts(cfg):
        sid = fp.stem
        if not (cfg / "workbuddy.db").is_file():
            continue
        row = _db_row(cfg, sid)
        if not row or row.get("deleted_at") is not None:
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        turns = _count_real_user_turns(text)
        if turns >= min_turns and (best is None or turns > best[0]):
            best = (turns, sid, row.get("cwd") or "", fp, text)
    if not best:
        return None
    return best[1], best[2], best[3], best[4]


# ---------------------------------------------------------------------------------------------
# 1. Every real transcript on this machine must pass the strict validator
# ---------------------------------------------------------------------------------------------
def test_real_jsonl_valid() -> int:
    print("== 1. 真实 JSONL 结构校验 ==")
    total = 0
    skipped_active = 0
    now = time.time()
    for base in (CN_REAL, AI_REAL):
        for fp in _iter_transcripts(base):
            # A transcript being actively written right now can legitimately contain an
            # in-flight tool call / interleaved results; skip files touched in the last 15s.
            if now - fp.stat().st_mtime < 15:
                skipped_active += 1
                continue
            txt = fp.read_text(encoding="utf-8")
            ok, err = validate_transcript_text(txt)
            assert ok, f"{fp} invalid: {err}"
            total += 1
    if total == 0 and skipped_active == 0:
        print("  SKIP: 未找到真实会话正文")
    else:
        print(f"  通过 {total} 个真实会话正文文件（严格校验：JSON 合法 / id 唯一 / 工具配对 / parentId 单链可达）" + (f"；跳过 {skipped_active} 个正在写入的活跃会话" if skipped_active else ""))
    return total or skipped_active


# ---------------------------------------------------------------------------------------------
# 2. Fork merge on a real transcript
# ---------------------------------------------------------------------------------------------
def _turn(sid: str, cwd: str, req_id: str, text: str, ts0: int, parent_last: str | None):
    recs = []
    parent = parent_last

    def add(obj):
        nonlocal parent
        recs.append(obj)
        parent = obj["id"]

    u = {
        "id": f"user-{req_id}",
        "timestamp": ts0,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "providerData": {"startsNewUserRequest": True, "agent": "cli", "conversationRequestId": req_id},
        "sessionId": sid,
        "cwd": cwd,
    }
    if parent:
        u["parentId"] = parent
    add(u)
    add({"id": f"reason-{req_id}", "parentId": u["id"], "timestamp": ts0 + 100, "type": "reasoning",
         "providerData": {"conversationRequestId": req_id, "stepSeq": 1}, "content": [], "sessionId": sid})
    add({"id": f"fc-{req_id}", "parentId": f"reason-{req_id}", "timestamp": ts0 + 200, "type": "function_call",
         "name": "Read", "callId": f"call-{req_id}", "arguments": "{}",
         "providerData": {"conversationRequestId": req_id, "stepSeq": 1}, "sessionId": sid})
    add({"id": f"fr-{req_id}", "parentId": f"fc-{req_id}", "timestamp": ts0 + 300, "type": "function_call_result",
         "name": "Read", "callId": f"call-{req_id}", "status": "completed", "output": {"type": "text", "text": "ok"},
         "sessionId": sid})
    add({"id": f"asst-{req_id}", "parentId": f"fr-{req_id}", "timestamp": ts0 + 400, "type": "message",
         "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": f"完成：{text}"}],
         "providerData": {"conversationRequestId": req_id, "stepSeq": 1}, "sessionId": sid})
    return recs, parent


def test_jsonl_merge_fork():
    print("== 2. 真实会话上的分叉合并（两边各做一半任务） ==")
    found = _find_session_with_turns(CN_REAL, min_turns=2)
    if not found:
        print("  SKIP: 国内原版没有 >=2 轮的真实会话可用来做分叉测试")
        return
    sid, cwd, fp, orig_text = found
    objs, raws, err = parse_jsonl_text(orig_text)
    assert not err, err
    cut = 0
    for i, o in enumerate(objs):
        if o.get("type") == "message" and o.get("role") == "user":
            cut = i
    prefix_text = "\n".join(raws[:cut]) + "\n"
    parent_last = None
    for o in reversed(objs[:cut]):
        if o.get("id"):
            parent_last = o["id"]
            break
    turn_a, _ = _turn(sid, cwd, "branch-a", "分支A：继续完成剩余任务A", 1800000000000, parent_last)
    turn_b, _ = _turn(sid, cwd, "branch-b", "分支B：换账号继续完成剩余任务B", 1800000100000, parent_last)
    text_a = prefix_text + "\n".join(json.dumps(x, ensure_ascii=False) for x in turn_a) + "\n"
    text_b = prefix_text + "\n".join(json.dumps(x, ensure_ascii=False) for x in turn_b) + "\n"
    merged, info = merge_transcripts([(text_a, None), (text_b, None)], sid, dst_plans_dir=None)
    assert merged is not None, f"merge failed: {info}"
    ok, verr = validate_transcript_text(merged)
    assert ok, verr
    merged_objs = [json.loads(line) for line in merged.splitlines() if line.strip()]
    ids = [o.get("id") for o in merged_objs if o.get("id")]
    assert len(ids) == len(set(ids)), "duplicate ids after merge"
    joined = "\n".join(json.dumps(o, ensure_ascii=False) for o in merged_objs)
    assert "分支A" in joined and "分支B" in joined, "lost a branch"
    idx_a = next(i for i, o in enumerate(merged_objs) if o.get("id") == "user-branch-a")
    idx_b = next(i for i, o in enumerate(merged_objs) if o.get("id") == "user-branch-b")
    assert idx_a < idx_b
    by_id = {o["id"]: o for o in merged_objs if o.get("id")}
    chain_nodes = {o["id"] for o in merged_objs if o.get("id") and o.get("type") in ("message", "reasoning", "function_call", "function_call_result")}
    # A compacted session intentionally re-roots its chain (logicalParentId w/o parentId);
    # for those the validator only checks acyclicity/forward links, so skip the strict walk.
    has_compact = any(
        o.get("type") in ("message", "reasoning", "function_call", "function_call_result")
        and o.get("logicalParentId") is not None
        and o.get("parentId") is None
        for o in merged_objs
    )
    walked, cur = set(), merged_objs[-1]["id"]
    while cur and cur not in walked:
        walked.add(cur)
        cur = by_id[cur].get("parentId")
    if not has_compact:
        assert not (chain_nodes - walked), f"unreachable chain nodes: {len(chain_nodes - walked)}"
    print(f"  分叉合并成功：{sid[:8]}… 总记录 {len(merged_objs)}，两条分支均保留（{'含压缩节点，校验器已通过' if has_compact else f'tip 回溯 {len(walked)} 个节点单链可达'}）")
    merged2, _ = merge_transcripts([(merged, None), (merged, None)], sid, dst_plans_dir=None)
    assert merged2 == merged, "merge not idempotent"
    bad = merged.replace('"type": "message"', "BROKEN LINE", 1)
    m3, info3 = merge_transcripts([(bad, None)], sid, dst_plans_dir=None)
    assert m3 is None and not info3["ok"]
    print("  幂等性 & 损坏输入保护（拒绝覆盖）通过")


# ---------------------------------------------------------------------------------------------
# 3. Four-way simulation on copies of the real profiles
# ---------------------------------------------------------------------------------------------
def _copy_profile_to(src_cfg: Path, dst_cfg: Path):
    dst_cfg.mkdir(parents=True, exist_ok=True)
    snapshot_db(str(src_cfg / "workbuddy.db"), str(dst_cfg / "workbuddy.db"))
    for fn in ("keyblob", "device-id", "device-id.machine", "login-device-nonce", "settings.json", "models.json",
               "mcp.json", "mcp-approvals.json", "user-state.json"):
        if (src_cfg / fn).is_file():
            shutil.copy2(src_cfg / fn, dst_cfg / fn)
    for rel in ("storage/skeleton/account-snapshot.json", "app/app-config.json"):
        if (src_cfg / rel).is_file():
            d = dst_cfg / rel
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_cfg / rel, d)
    if (src_cfg / "local_storage").is_dir():
        shutil.copytree(src_cfg / "local_storage", dst_cfg / "local_storage", dirs_exist_ok=True)
    if (src_cfg / "projects").is_dir():
        shutil.copytree(src_cfg / "projects", dst_cfg / "projects", dirs_exist_ok=True)
    for uid_dir in src_cfg.glob("user-*-personal"):
        shutil.copytree(uid_dir, dst_cfg / uid_dir.name, dirs_exist_ok=True)
    # model catalog snapshots (main-app scope + markers) so cross-brand model mapping works on copies
    storage_src = src_cfg / "storage"
    if storage_src.is_dir():
        for scope in storage_src.glob("user-*-personal/scoped/*"):
            for fn in ("wb-product-config.json", "conversation-list.json", "home.json", "preferences.json", "input-menu-snapshot.json"):
                s = scope / fn
                if s.is_file():
                    d = dst_cfg / scope.relative_to(src_cfg) / fn
                    d.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(s, d)
    for sub in ("tasks", "plans", "artifact-index", "changes-index", "changes-detail", "memory"):
        if (src_cfg / sub).is_dir():
            shutil.copytree(src_cfg / sub, dst_cfg / sub, dirs_exist_ok=True)
    if (src_cfg / "skills").is_dir():
        shutil.copytree(src_cfg / "skills", dst_cfg / "skills", dirs_exist_ok=True)


def _pick_any_session_with_transcript(cfg: Path):
    """Pick a settled (not being written, structurally valid) session with a transcript."""
    for fp in _iter_transcripts(cfg):
        sid = fp.stem
        try:
            if time.time() - fp.stat().st_mtime < 20:
                continue
            ok, _err = validate_transcript_text(fp.read_text(encoding="utf-8"))
            if not ok:
                continue
        except Exception:
            continue
        row = _db_row(cfg, sid)
        if row and row.get("deleted_at") is None and row.get("cwd"):
            return sid, row
    return None, None


def test_four_way_simulation():
    print("== 3. 四端互通同步模拟（全部在临时副本） ==")
    if not (CN_REAL / "workbuddy.db").is_file() or not (AI_REAL / "workbuddy.db").is_file():
        print("  SKIP: 需要同时安装并登录过国内原版与国际原版（~/.workbuddy 与 ~/.workbuddy-ai）")
        return
    cn_pick = _pick_any_session_with_transcript(CN_REAL)
    ai_pick = _pick_any_session_with_transcript(AI_REAL)
    if not cn_pick[0] or not ai_pick[0]:
        print("  SKIP: 至少一端没有可用的会话正文")
        return
    cn_sid = cn_pick[0]
    ai_sid = ai_pick[0]

    tmp = Path(tempfile.mkdtemp(prefix="wbms_sim_"))
    print("  sim root:", tmp)
    base_profiles = build_profiles()
    sim_profiles = {}
    for key in ("cn-main", "ai-main", "cn-clone", "ai-clone"):
        bp = base_profiles[key]
        sim_cfg = tmp / key / "cfg"
        sim_cfg.mkdir(parents=True, exist_ok=True)
        sim_profiles[key] = InstanceProfile(
            key=key, label=bp.label + "(模拟)", brand=bp.brand, kind=bp.kind, exe_path=bp.exe_path,
            work_dir=bp.work_dir, config_dir=str(sim_cfg), user_data_dir=str(sim_cfg / "app"),
            auth_id=bp.auth_id, scheme=bp.scheme, instance_number=bp.instance_number,
        )
    _copy_profile_to(CN_REAL, Path(sim_profiles["cn-main"].config_dir))
    _copy_profile_to(AI_REAL, Path(sim_profiles["ai-main"].config_dir))
    Path(sim_profiles["cn-clone"].config_dir).mkdir(parents=True, exist_ok=True)
    Path(sim_profiles["ai-clone"].config_dir).mkdir(parents=True, exist_ok=True)

    # Inject a "missing cwd" session into the CN copy: transcript on disk, DB cwd points to a
    # directory that no longer exists, a space row offers a valid create_folder_path.
    recovered_ws = tmp / "recovered_ws"
    recovered_ws.mkdir()
    missing_ws = tmp / "vanished_workspace"
    injected_sid = str(uuid.uuid4())
    sim_cn_cfg = Path(sim_profiles["cn-main"].config_dir)
    src_txt = None
    for fp in _iter_transcripts(sim_cn_cfg):
        if fp.stem == cn_sid:
            src_txt = fp.read_text(encoding="utf-8")
            src_proj_dir = fp.parent
            break
    assert src_txt
    (src_proj_dir / f"{injected_sid}.jsonl").write_text(src_txt, encoding="utf-8")
    con = sqlite3.connect(sim_profiles["cn-main"].db_path)
    now_ms = int(time.time() * 1000)
    con.execute(
        "INSERT INTO spaces (id,user_id,device_id,name,primary_folder_path,create_folder_path,created_at,updated_at,transport,deleted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("space-sim-recovered", "sim-uid", "sim-dev", "sim", str(recovered_ws), str(recovered_ws), now_ms, now_ms, "local", -1),
    )
    con.execute(
        "INSERT INTO sessions (id,cwd,user_id,title,status,created_at,updated_at,last_activity_at,is_playground,transport,unread,space_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (injected_sid, str(missing_ws), cn_pick[1].get("user_id") or "", "缺目录测试会话", "completed",
         now_ms, now_ms, now_ms, 0, "local", 0, "space-sim-recovered"),
    )
    con.commit()
    con.close()

    # Inject a brand-new AI session using a model that may not exist on CN (hy4flash-free):
    # the cross-brand sync must map it to a CN-valid model on arrival.
    ai_new_sid = str(uuid.uuid4())
    sim_ai_cfg = Path(sim_profiles["ai-main"].config_dir)
    src_ai_txt = None
    for fp in _iter_transcripts(sim_ai_cfg):
        if fp.stem == ai_sid:
            src_ai_txt = fp.read_text(encoding="utf-8")
            break
    assert src_ai_txt
    ai_cwd = ai_pick[1].get("cwd")
    (sim_ai_cfg / "projects" / workspace_key_candidates(ai_cwd)[0] / f"{ai_new_sid}.jsonl").write_text(src_ai_txt, encoding="utf-8")
    con = sqlite3.connect(sim_profiles["ai-main"].db_path)
    con.execute(
        "INSERT INTO sessions (id,cwd,user_id,title,status,created_at,updated_at,last_activity_at,is_playground,model,context_window,transport,unread) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ai_new_sid, ai_cwd, ai_pick[1].get("user_id") or "", "跨品牌模型映射测试会话", "completed", now_ms, now_ms, now_ms, 0,
         "hy4flash-free", 200000, "local", 0),
    )
    con.commit()
    con.close()

    cfg = {
        "cross_brand": True, "sync_skills": True, "sync_user_config": True, "cross_brand_identity": False,
        "auto_daemon": False, "sync_interval_sec": 20, "repair_missing_cwd": True,
        "delete_missing_cwd": False,  # this simulation explicitly tests missing-cwd repair
    }
    engine = SyncEngine(profiles=sim_profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
    rt = {k: {"running": False} for k in sim_profiles}

    # 3a. clone seeding + auth/config
    engine.ensure_clone_ready("cn-clone", runtime=rt)
    engine.ensure_clone_ready("ai-clone", runtime=rt)
    for clone_key, orig_key in (("cn-clone", "cn-main"), ("ai-clone", "ai-main")):
        c, o = sim_profiles[clone_key], sim_profiles[orig_key]
        assert os.path.isfile(c.db_path), "clone db not seeded"
        assert sha256_file(os.path.join(c.config_dir, "keyblob")) == sha256_file(os.path.join(o.config_dir, "keyblob"))
        assert open(os.path.join(c.config_dir, "device-id"), "rb").read() == open(os.path.join(o.config_dir, "device-id"), "rb").read()
        assert os.path.isfile(os.path.join(c.config_dir, "settings.json"))
    print("  分身初始化：keyblob/device-id/settings/数据库种子 全部对齐校验通过")

    # 3b. full 4-way sync
    rep = engine.sync_all(reason="sim-4way", force_full=True, runtime=rt)
    print("  sync report sessions:", {k: v for k, v in rep["sessions"].items() if k != "per_target"})
    if rep.get("model_mappings"):
        print("  model mappings:", json.dumps(rep["model_mappings"], ensure_ascii=False))
    assert not rep["errors"], rep["errors"]

    # Expected synced set: non-deleted sessions of the copies, minus sessions that are being
    # written right now / structurally invalid (sync protects them by skipping) and empty
    # untitled stubs. The two injected test sessions are always expected.
    now_ts = time.time()
    expected_ids: set[str] = set()
    skipped_active: set[str] = set()
    kept_local: set[str] = set()
    existing_live: dict[str, set[str]] = {}
    for key in ("cn-main", "ai-main"):
        sp = sim_profiles[key]
        tmap: dict[str, list[Path]] = {}
        for fp in _iter_transcripts(Path(sp.config_dir)):
            tmap.setdefault(fp.stem, []).append(fp)
        con = sqlite3.connect(sp.db_path)
        existing_live[key] = {r[0] for r in con.execute("SELECT id FROM sessions WHERE deleted_at IS NULL")}
        for sid, title, custom_title in con.execute("SELECT id, title, custom_title FROM sessions WHERE deleted_at IS NULL"):
            tps = tmap.get(sid) or []
            if not tps:
                if not (title or custom_title):
                    kept_local.add(sid)  # brand-new empty untitled stub -> not imported, but stays where it already is
                    continue
                expected_ids.add(sid)
                continue
            active_or_bad = False
            for fp in tps:
                try:
                    if now_ts - fp.stat().st_mtime < 15:
                        active_or_bad = True
                        break
                    ok_v, _e = validate_transcript_text(fp.read_text(encoding="utf-8"))
                    if not ok_v:
                        active_or_bad = True
                        break
                except Exception:
                    active_or_bad = True
                    break
            if active_or_bad:
                skipped_active.add(sid)
            else:
                expected_ids.add(sid)
        con.close()
    expected_ids |= {injected_sid, ai_new_sid}
    print(f"  预期互通会话数: {len(expected_ids)}" + (f"（另有 {len(skipped_active)} 个正在写入/暂不完整的活跃会话按保护策略跳过）" if skipped_active else ""))

    catalogs = {k: load_model_catalog(p) for k, p in sim_profiles.items()}
    for key, p in sim_profiles.items():
        ok, msg = integrity_check(p.db_path, full=True)
        assert ok, f"{key} db integrity failed: {msg}"
        uid = get_uid(p)
        con = sqlite3.connect(p.db_path)
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute("SELECT * FROM sessions WHERE deleted_at IS NULL")]
        ids = {r["id"] for r in rows}
        # active/incomplete sessions are skipped by sync: they stay only where they already were;
        # empty untitled stubs stay on originals and on clones seeded from them
        all_live = existing_live.get("cn-main", set()) | existing_live.get("ai-main", set())
        exp_key = expected_ids | (skipped_active & existing_live.get(key, set())) | (kept_local & all_live)
        assert ids == exp_key, f"{key} session set mismatch: missing={exp_key - ids}, extra={ids - exp_key}"
        for r in rows:
            if r["id"] in skipped_active:
                continue  # live/being-written session: protected (skipped) by sync, validated elsewhere
            assert r["user_id"] == uid, f"{key} {r['id']} user_id {r['user_id']} != {uid}"
            assert r["transport"] == "local"
            assert r["deleted_at"] is None
            assert r["project_id"] is None and r["buddy_snapshot_id"] is None and r["buddy_binding_json"] is None
            assert os.path.isdir(r["cwd"]), f"{key} {r['id']} cwd missing: {r['cwd']}"
            keys = workspace_key_candidates(r["cwd"])
            tp = os.path.join(p.projects_dir, keys[0], f"{r['id']}.jsonl")
            assert os.path.isfile(tp), f"{key} transcript missing: {tp}"
            okv, verr = validate_transcript_text(open(tp, encoding="utf-8").read())
            assert okv, f"{key} {r['id']} transcript invalid: {verr}"
        con.close()

    # model mapping checks (print the rows so regressions are easy to spot)
    con = sqlite3.connect(sim_profiles["cn-main"].db_path)
    row = con.execute("SELECT model, context_window, title FROM sessions WHERE id=?", (ai_sid,)).fetchone()
    print("  AI session imported into CN: model=%s context_window=%s title=%s" % row)
    row = con.execute("SELECT model, context_window, title FROM sessions WHERE id=?", (ai_new_sid,)).fetchone()
    print("  brand-new AI session mapped into CN: model=%s context_window=%s title=%s" % row)
    cn_cat = catalogs["cn-main"]
    assert row and (row[0] is None or not cn_cat or row[0] in cn_cat), f"new AI session model {row[0] if row else None} not valid on CN"
    con.close()
    con = sqlite3.connect(sim_profiles["ai-main"].db_path)
    row = con.execute("SELECT model, context_window, title FROM sessions WHERE id=?", (cn_sid,)).fetchone()
    print("  CN session imported into AI: model=%s context_window=%s title=%s" % row)
    con.close()
    print("  新跨品牌会话到达后自动映射为目标端合法模型 ✓")

    # transcripts identical across all 4 instances; injected missing-cwd session repaired
    for sid in (cn_sid, ai_sid, injected_sid, ai_new_sid):
        hashes = set()
        for key, p in sim_profiles.items():
            con = sqlite3.connect(p.db_path)
            cwd = con.execute("SELECT cwd FROM sessions WHERE id=?", (sid,)).fetchone()[0]
            con.close()
            if sid == injected_sid:
                assert Path(cwd).resolve() == recovered_ws.resolve(), f"{key} cwd not repaired: {cwd}"
            tp = os.path.join(p.projects_dir, workspace_key_candidates(cwd)[0], f"{sid}.jsonl")
            hashes.add(hashlib.sha256(open(tp, "rb").read()).hexdigest())
        assert len(hashes) == 1, f"{sid} transcripts differ across instances!"
    print("  四端正文内容哈希完全一致 ✓；cwd 缺失会话已按 space.create_folder_path 映射到有效目录 ✓")

    # 3c. fork divergence across instances
    p_cn_clone, p_ai_main = sim_profiles["cn-clone"], sim_profiles["ai-main"]
    con = sqlite3.connect(p_cn_clone.db_path)
    cwd = con.execute("SELECT cwd FROM sessions WHERE id=?", (cn_sid,)).fetchone()[0]
    con.close()
    key = workspace_key_candidates(cwd)[0]
    fp_clone = Path(p_cn_clone.projects_dir) / key / f"{cn_sid}.jsonl"
    fp_ai = Path(p_ai_main.projects_dir) / key / f"{cn_sid}.jsonl"
    base_text = fp_clone.read_text(encoding="utf-8")
    base_objs, _, _ = parse_jsonl_text(base_text)
    last_id = next(o["id"] for o in reversed(base_objs) if o.get("id"))
    tA, _ = _turn(cn_sid, cwd, "req-sim-a", "模拟：国内分身继续做步骤A", int(time.time() * 1000), last_id)
    tB, _ = _turn(cn_sid, cwd, "req-sim-b", "模拟：国际原版继续做步骤B", int(time.time() * 1000) + 5000, last_id)
    fp_clone.write_text(base_text + "\n".join(json.dumps(x, ensure_ascii=False) for x in tA) + "\n", encoding="utf-8")
    fp_ai.write_text(base_text + "\n".join(json.dumps(x, ensure_ascii=False) for x in tB) + "\n", encoding="utf-8")
    con = sqlite3.connect(p_ai_main.db_path)
    con.execute("UPDATE sessions SET updated_at=updated_at+10000, title='已续做（模拟）' WHERE id=?", (cn_sid,))
    con.commit()
    con.close()

    rep2 = engine.sync_all(reason="sim-fork", runtime=rt)
    assert not rep2["errors"], rep2["errors"]
    all_texts = []
    for key2, p in sim_profiles.items():
        tp = Path(p.projects_dir) / key / f"{cn_sid}.jsonl"
        txt = tp.read_text(encoding="utf-8")
        okv, verr = validate_transcript_text(txt)
        assert okv, f"{key2} merged invalid: {verr}"
        assert "模拟：国内分身继续做步骤A" in txt and "模拟：国际原版继续做步骤B" in txt, f"{key2} lost branch after merge!"
        all_texts.append(txt)
        con = sqlite3.connect(p.db_path)
        t = con.execute("SELECT title FROM sessions WHERE id=?", (cn_sid,)).fetchone()[0]
        con.close()
        assert "已续做" in (t or ""), f"{key2} title not updated: {t}"
    assert len({hashlib.sha256(t.encode()).hexdigest() for t in all_texts}) == 1, "merged texts differ across instances"
    print("  分叉续聊合并：国内分身步骤A + 国际原版步骤B 均保留，四端收敛为同一份合法正文，标题更新同步 ✓")

    # 3d. skills sync (valid propagation + broken quarantine + backup + verify)
    cn_skills = Path(sim_profiles["cn-main"].skills_dir)
    skill_dir = cn_skills / "测试同步技能"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: 测试同步技能\ndescription: demo skill for sync test\n---\n\n# 测试同步技能\n步骤说明\n", encoding="utf-8")
    (skill_dir / "scripts" / "run.py").write_text("print('hello skill')\n", encoding="utf-8")
    bad_dir = Path(sim_profiles["ai-main"].skills_dir) / "残缺技能"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "README.txt").write_text("no skill md", encoding="utf-8")
    ai_clone_skill = Path(sim_profiles["ai-clone"].skills_dir) / "测试同步技能"
    ai_clone_skill.mkdir(parents=True, exist_ok=True)
    (ai_clone_skill / "SKILL.md").write_text("---\nname: 测试同步技能\ndescription: old\n---\nold\n", encoding="utf-8")

    rep3 = engine.sync_all(reason="sim-skills", runtime=rt)
    print("  skills report:", rep3["skills"])
    assert rep3["skills"]["verify_failures"] == 0
    for key2, p in sim_profiles.items():
        d = Path(p.skills_dir) / "测试同步技能"
        assert (d / "SKILL.md").is_file() and (d / "scripts" / "run.py").is_file(), f"{key2} skill not synced"
        assert (d / "scripts" / "run.py").read_text(encoding="utf-8") == "print('hello skill')\n"
        if key2 != "ai-main":
            assert not (Path(p.skills_dir) / "残缺技能").exists(), f"{key2} broken skill propagated!"
    assert (Path(sim_profiles["ai-main"].skills_dir) / "残缺技能").exists(), "user's own folder must be kept untouched"
    skill_backups = list((tmp / "appdata" / "backups" / "skills").glob("*/*/skills/测试同步技能/SKILL.md"))
    assert skill_backups, "skill backup not found!"
    print(f"  Skills 同步：4 端文件 SHA-256 校验一致，残缺技能被拦截，覆盖前已备份（{len(skill_backups)} 份备份）✓")

    # 3e. health audit after sync
    for key2, p in sim_profiles.items():
        aud = audit_profile(engine, p)
        # a live session captured mid-write may look incomplete in the frozen copy; ignore it
        if skipped_active:
            aud["issues"] = [i for i in (aud.get("issues") or []) if i.get("session_id") not in skipped_active]
        if aud["issues"]:
            print(f"  AUDIT {key2}: issues={json.dumps(aud['issues'], ensure_ascii=False)[:500]}")
        assert not aud["issues"], f"{key2} audit issues remain"
        assert aud["db_ok"]
    print("  四端健康体检：0 问题，数据库 integrity_check 全部 ok ✓")

    # 3f. repair test: corrupt one transcript + break user_id, then audit & repair
    p_cn = sim_profiles["cn-main"]
    tp = Path(p_cn.projects_dir) / key / f"{cn_sid}.jsonl"
    tp.write_text(tp.read_text(encoding="utf-8").replace('"type": "message"', "BROKEN", 1), encoding="utf-8")
    con = sqlite3.connect(p_cn.db_path)
    con.execute("UPDATE sessions SET user_id='wrong-uid' WHERE id=?", (cn_sid,))
    con.commit()
    con.close()
    aud_bad = audit_profile(engine, p_cn)
    codes = {c for i in aud_bad["issues"] for c in i["codes"]}
    assert "transcript_invalid" in codes and "uid_mismatch" in codes, codes
    rr = repair_profile(engine, p_cn, audit=aud_bad, other_profiles=[sim_profiles["cn-clone"]], log=log)
    print("  repair result:", rr["repaired"], "repaired,", len(rr["unrepaired"]), "unrepaired")
    aud_after = audit_profile(engine, p_cn)
    assert not aud_after["issues"], f"issues remain after repair: {aud_after['issues']}"
    print("  损坏修复测试：破坏的 JSONL + 错误 user_id 被自动修复并通过体检 ✓")

    shutil.rmtree(tmp, ignore_errors=True)
    print("  临时模拟目录已清理")


def main():
    # Isolate %LOCALAPPDATA% so auth-file helpers and logs never touch the real machine's paths
    iso = Path(tempfile.mkdtemp(prefix="wbms_lad_"))
    old_lad = os.environ.get("LOCALAPPDATA")
    os.environ["LOCALAPPDATA"] = str(iso)
    try:
        n = test_real_jsonl_valid()
        test_jsonl_merge_fork()
        test_four_way_simulation()
    except Exception as e:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print("\nLIVE-DATA TESTS FAILED:", e)
        return 1
    finally:
        if old_lad is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old_lad
        shutil.rmtree(iso, ignore_errors=True)
    print("\nALL CORE TESTS PASSED" if n else "\nALL CORE TESTS PASSED (no real data: skipped)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

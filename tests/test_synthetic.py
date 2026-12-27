"""Self-contained, reproducible test suite for WorkBuddy MultiSync.

Does NOT read or touch any real WorkBuddy data: everything is generated in a temp dir
(fake profiles, fake keyblob/auth files, fake SQLite DBs with the real schema, fake JSONL
transcripts, fake model catalogs, fake skills). Safe to run on any machine with Python 3.10+.

Run:
    python tests/test_synthetic.py
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app_src"))
# Console-independent output (GitHub Actions runners default to cp1252)
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

from wbms.db_util import integrity_check  # noqa: E402
from wbms.health import audit_profile, repair_profile  # noqa: E402
from wbms.jsonl_merge import merge_transcripts, parse_jsonl_text, validate_transcript_text  # noqa: E402
from wbms.model_map import load_model_catalog, resolve_model_for_target  # noqa: E402
from wbms.paths import sha256_file, workspace_key_candidates  # noqa: E402
from wbms.profiles import InstanceProfile, get_uid  # noqa: E402
from wbms.sync_engine import SyncEngine  # noqa: E402

# --- Schema copied from a real WorkBuddy database (structure only, no user data) -------------
SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    cwd TEXT NOT NULL,
    user_id TEXT NOT NULL,
    title TEXT,
    custom_title TEXT,
    status TEXT NOT NULL DEFAULT 'Pending',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_activity_at INTEGER,
    deleted_at INTEGER,
    is_playground INTEGER NOT NULL DEFAULT 0,
    source_mode TEXT,
    is_background_automation INTEGER,
    mode TEXT,
    model TEXT,
    expert_id TEXT,
    expert_locale TEXT,
    expert_runtime_identity TEXT,
    expert_marketplace TEXT,
    permission_mode TEXT,
    use_sandbox_cli INTEGER,
    project_id TEXT,
    plugin_context_json TEXT,
    addon_selection TEXT,
    session_settings TEXT,
    last_user_prompt_expert_selection TEXT,
    context_window INTEGER,
    buddy_snapshot_id TEXT,
    buddy_binding_json TEXT,
    thought_level TEXT,
    transport TEXT NOT NULL DEFAULT 'local',
    conversation_origin TEXT,
    visibility TEXT,
    group_id TEXT,
    group_title TEXT,
    agent_dirty INTEGER,
    agent_dirty_at INTEGER,
    agent_last_synced INTEGER,
    verified_at INTEGER,
    unread INTEGER NOT NULL DEFAULT 0,
    space_id TEXT,
    released_from_automation_id TEXT
);
CREATE TABLE session_usage (
    session_id TEXT PRIMARY KEY,
    used INTEGER NOT NULL,
    size INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    credit_json TEXT
);
CREATE TABLE spaces (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    name TEXT NOT NULL,
    primary_folder_path TEXT,
    create_folder_path TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    transport TEXT NOT NULL DEFAULT 'local',
    conversation_origin TEXT,
    deleted_at INTEGER NOT NULL DEFAULT -1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source_kind TEXT,
    last_activity_at INTEGER
);
CREATE TABLE local_skills (
    file_path TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    override_key TEXT,
    source TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    description_zh TEXT,
    description_en TEXT,
    display_name TEXT,
    display_name_en TEXT,
    when_to_use TEXT,
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    version TEXT,
    meta_json TEXT,
    icon_source TEXT,
    icon_url TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    disable_model_invocation INTEGER NOT NULL DEFAULT 0,
    user_invocable INTEGER NOT NULL DEFAULT 1,
    mtime_ms INTEGER NOT NULL,
    size INTEGER NOT NULL,
    meta_mtime_ms INTEGER,
    meta_size INTEGER,
    package_mtime_ms INTEGER,
    content_baseline_at INTEGER,
    tags_zh_json TEXT,
    tags_en_json TEXT,
    license TEXT,
    version_descriptor_mtime_ms INTEGER,
    version_descriptor_size INTEGER,
    indexed_at INTEGER NOT NULL
);
CREATE TABLE skill_sync_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

S_CN1 = "11111111-1111-4111-8111-111111111111"
S_CN2 = "22222222-2222-4222-8222-222222222222"
S_CN3_DELETED = "33333333-3333-4333-8333-333333333333"
S_CN4_ACTIVE = "44444444-4444-4444-8444-444444444444"
S_AI1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
S_AI2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

CN_UID = "cn-test-uid-0001"
AI_UID = "ai-test-uid-0002"
CN_MODELS = [
    {"id": "hy4flash-free", "isDefault": True, "contextWindow": {"defaultLength": 200000}},
    {"id": "shared-model", "contextWindow": {"defaultLength": 128000}},
    {"id": "cn-only-model", "contextWindow": {"defaultLength": 64000}},
    {"id": "kimi-k2.5", "contextWindow": {"defaultLength": 128000}},
]
AI_MODELS = [
    {"id": "hy4flash-free", "isDefault": True, "contextWindow": {"defaultLength": 200000}},
    {"id": "shared-model", "contextWindow": {"defaultLength": 128000}},
    {"id": "kimi-k3.2-flash", "contextWindow": {"defaultLength": 256000}},
    {"id": "ai-only-unknown-model", "contextWindow": {"defaultLength": 300000}},
]


def log(level, msg):
    print(f"    [{level}] {msg}", flush=True)


# ---------------------------------------------------------------------------------------------
# Synthetic transcript helpers
# ---------------------------------------------------------------------------------------------
def _turn(sid: str, cwd: str, req_id: str, text: str, ts0: int, parent_last: str | None):
    """One healthy turn: user message -> reasoning -> function_call -> result -> assistant."""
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
    add(
        {
            "id": f"reason-{req_id}",
            "parentId": u["id"],
            "timestamp": ts0 + 100,
            "type": "reasoning",
            "providerData": {"conversationRequestId": req_id, "stepSeq": 1},
            "content": [],
            "sessionId": sid,
        }
    )
    add(
        {
            "id": f"fc-{req_id}",
            "parentId": f"reason-{req_id}",
            "timestamp": ts0 + 200,
            "type": "function_call",
            "name": "Read",
            "callId": f"call-{req_id}",
            "arguments": "{}",
            "providerData": {"conversationRequestId": req_id, "stepSeq": 1},
            "sessionId": sid,
        }
    )
    add(
        {
            "id": f"fr-{req_id}",
            "parentId": f"fc-{req_id}",
            "timestamp": ts0 + 300,
            "type": "function_call_result",
            "name": "Read",
            "callId": f"call-{req_id}",
            "status": "completed",
            "output": {"type": "text", "text": "ok"},
            "sessionId": sid,
        }
    )
    add(
        {
            "id": f"asst-{req_id}",
            "parentId": f"fr-{req_id}",
            "timestamp": ts0 + 400,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": f"完成：{text}"}],
            "providerData": {"conversationRequestId": req_id, "stepSeq": 1},
            "sessionId": sid,
        }
    )
    return recs, parent


def build_transcript(sid: str, cwd: str, texts: list[str], base_ts: int = 1800000000000) -> str:
    lines = []
    parent = None
    for i, text in enumerate(texts):
        recs, parent = _turn(sid, cwd, f"req-{sid[:4]}-{i}", text, base_ts + i * 10000, parent)
        lines += [json.dumps(r, ensure_ascii=False) for r in recs]
    return "\n".join(lines) + "\n"


def append_turn(text: str, sid: str, cwd: str, req_id: str, ts0: int, base_text: str) -> str:
    objs, _, err = parse_jsonl_text(base_text)
    assert not err, err
    last_id = next(o["id"] for o in reversed(objs) if o.get("id"))
    recs, _ = _turn(sid, cwd, req_id, text, ts0, last_id)
    return base_text + "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n"


def write_transcript(cfg: Path, sid: str, cwd: str, text: str) -> Path:
    d = cfg / "projects" / workspace_key_candidates(cwd)[0]
    d.mkdir(parents=True, exist_ok=True)
    fp = d / f"{sid}.jsonl"
    fp.write_text(text, encoding="utf-8")
    return fp


# ---------------------------------------------------------------------------------------------
# Synthetic profile fixture
# ---------------------------------------------------------------------------------------------
def _make_profile(tmp: Path, key: str, label: str, brand: str, kind: str, scheme: str, inst: str = "") -> InstanceProfile:
    cfg = tmp / "profiles" / key
    cfg.mkdir(parents=True, exist_ok=True)
    return InstanceProfile(
        key=key,
        label=label,
        brand=brand,
        kind=kind,
        exe_path=str(tmp / "fake_install" / "WorkBuddy.exe"),
        work_dir=str(tmp / "fake_install"),
        config_dir=str(cfg),
        user_data_dir=str(cfg / "app"),
        auth_id=f"wbms-synthetic-{brand}",
        scheme=scheme,
        instance_number=inst,
    )


def _insert_session(con: sqlite3.Connection, **kw):
    cols = list(kw.keys())
    con.execute(
        f"INSERT INTO sessions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        [kw[c] for c in cols],
    )


def _write_catalog(cfg: Path, uid: str, models: list[dict]):
    scope = cfg / "storage" / f"user-{uid}-personal" / "scoped" / "c7389fe09fa872c0"
    scope.mkdir(parents=True, exist_ok=True)
    (scope / "wb-product-config.json").write_text(
        json.dumps({"product-config-snapshot": {"data": {"models": models}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    # Marker that this is the main-app scope (see model_map.load_model_catalog)
    (scope / "conversation-list.json").write_text("{}", encoding="utf-8")


def _seed_main_profile(p: InstanceProfile, uid: str, nickname: str, models: list[dict], brand: str):
    cfg = Path(p.config_dir)
    for sub in ("app/session", "storage/skeleton", "auth", "user-" + uid + "-personal", "memory", "local_storage"):
        (cfg / sub).mkdir(parents=True, exist_ok=True)
    (cfg / "keyblob").write_bytes(f"SYNTHETIC-KEYBLOB-{brand}-".encode() + b"x" * 32)
    (cfg / "device-id").write_text(f"device-{brand}", encoding="utf-8")
    (cfg / "device-id.machine").write_text(f"machine-{brand}", encoding="utf-8")
    (cfg / "login-device-nonce").write_text(f"nonce-{brand}", encoding="utf-8")
    (cfg / "settings.json").write_text(json.dumps({"theme": "dark", "enabledPlugins": {"demo": True}}), encoding="utf-8")
    (cfg / "models.json").write_text("{}", encoding="utf-8")
    (cfg / "app" / "app-config.json").write_text(json.dumps({"locale": "zh-CN"}), encoding="utf-8")
    (cfg / "app" / "session" / "Local State").write_text("{}", encoding="utf-8")
    (cfg / "storage" / "skeleton" / "account-snapshot.json").write_text(
        json.dumps({"version": 1, "primary": {"uid": uid, "nickname": nickname}}, ensure_ascii=False), encoding="utf-8"
    )
    from wbms.profiles import auth_file_path

    if brand == "cn":
        (cfg / "auth" / f"{p.auth_id}.info").write_text(json.dumps({"token": f"synthetic-{brand}"}), encoding="utf-8")
    else:
        # AI 5.12.x credential lives at the per-user global path (isolated via LOCALAPPDATA in tests)
        af = auth_file_path(p)
        os.makedirs(os.path.dirname(af), exist_ok=True)
        with open(af, "w", encoding="utf-8") as f:
            f.write(json.dumps({"token": f"synthetic-{brand}"}))
    (cfg / f"user-{uid}-personal" / "SOUL.md").write_text(f"# soul {brand}\n", encoding="utf-8")
    (cfg / "memory" / f"{uid}_memory.md").write_text(f"# memory {brand}\n", encoding="utf-8")
    (cfg / "local_storage" / "demo.info").write_text('"demo"', encoding="utf-8")
    _write_catalog(cfg, uid, models)


def build_fixture(tmp: Path) -> tuple[dict[str, InstanceProfile], dict]:
    ws_a = tmp / "workspace" / "alpha"
    ws_b = tmp / "workspace" / "beta"
    ws_c = tmp / "workspace" / "gamma"
    ws_missing = tmp / "workspace" / "does-not-exist"
    for d in (ws_a, ws_b, ws_c):
        d.mkdir(parents=True, exist_ok=True)

    profiles = {
        "cn-main": _make_profile(tmp, "cn-main", "国内原版", "cn", "original", "workbuddy"),
        "cn-clone": _make_profile(tmp, "cn-clone", "国内分身", "cn", "clone", "workbuddy2", "2"),
        "ai-main": _make_profile(tmp, "ai-main", "国际原版", "ai", "original", "workbuddyai"),
        "ai-clone": _make_profile(tmp, "ai-clone", "国际分身", "ai", "clone", "workbuddyai2", "2"),
    }
    cn = profiles["cn-main"]
    ai = profiles["ai-main"]
    _seed_main_profile(cn, CN_UID, "合成用户甲", CN_MODELS, "cn")
    _seed_main_profile(ai, AI_UID, "合成用户乙", AI_MODELS, "ai")

    now = int(time.time() * 1000)
    cn_cfg, ai_cfg = Path(cn.config_dir), Path(ai.config_dir)

    # ---------------- CN database ----------------
    con = sqlite3.connect(cn.db_path)
    con.executescript(SCHEMA)
    con.execute(
        "INSERT INTO spaces (id,user_id,device_id,name,primary_folder_path,create_folder_path,created_at,updated_at,transport,deleted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("space-alpha", CN_UID, "device-cn", "Alpha 空间", str(ws_a), str(ws_a), now, now, "local", -1),
    )
    con.execute(
        "INSERT INTO spaces (id,user_id,device_id,name,primary_folder_path,create_folder_path,created_at,updated_at,transport,deleted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("space-beta", CN_UID, "device-cn", "Beta 空间", str(ws_b), str(ws_b), now, now, "local", -1),
    )
    # CN1: normal session with space + companions; model shared-model
    _insert_session(
        con, id=S_CN1, cwd=str(ws_a), user_id=CN_UID, title="合成会话·国内甲", status="completed",
        created_at=now - 50000, updated_at=now - 1000, last_activity_at=now - 1000, deleted_at=None,
        is_playground=0, model="shared-model", context_window=128000, transport="local", unread=0, space_id="space-alpha",
    )
    # CN2: cwd missing on disk, space has create_folder_path -> must be repaired to ws_b; model cn-only-model
    _insert_session(
        con, id=S_CN2, cwd=str(ws_missing), user_id=CN_UID, title="合成会话·国内乙", status="completed",
        created_at=now - 40000, updated_at=now - 2000, last_activity_at=now - 2000, deleted_at=None,
        is_playground=0, model="cn-only-model", context_window=64000, transport="local", unread=0, space_id="space-beta",
    )
    # CN3: soft-deleted -> must never propagate
    _insert_session(
        con, id=S_CN3_DELETED, cwd=str(ws_a), user_id=CN_UID, title="已删除会话", status="completed",
        created_at=now - 30000, updated_at=now - 3000, last_activity_at=now - 3000, deleted_at=now - 3000,
        is_playground=0, model="shared-model", context_window=128000, transport="local", unread=0,
    )
    # CN4: still marked "working" in source -> must arrive as completed; cloud-bound fields must be cleared
    _insert_session(
        con, id=S_CN4_ACTIVE, cwd=str(ws_a), user_id=CN_UID, title="合成会话·国内丁", status="working",
        created_at=now - 20000, updated_at=now - 500, last_activity_at=now - 500, deleted_at=None,
        is_playground=0, model="hy4flash-free", context_window=200000, transport="local", unread=0,
        project_id="cloud-project", buddy_snapshot_id="snap-1", buddy_binding_json="{}",
    )
    con.executemany("INSERT INTO session_usage (session_id, used, size, updated_at) VALUES (?,?,?,?)", [
        (S_CN1, 10, 4096, now - 1000), (S_CN2, 5, 2048, now - 2000),
    ])
    con.commit()
    con.close()

    write_transcript(cn_cfg, S_CN1, str(ws_a), build_transcript(S_CN1, str(ws_a), ["请帮我分析 Alpha 数据集", "继续第二步"]))
    write_transcript(cn_cfg, S_CN2, str(ws_b), build_transcript(S_CN2, str(ws_b), ["生成 Beta 报告"]))
    write_transcript(cn_cfg, S_CN3_DELETED, str(ws_a), build_transcript(S_CN3_DELETED, str(ws_a), ["这条不应被同步"]))
    write_transcript(cn_cfg, S_CN4_ACTIVE, str(ws_a), build_transcript(S_CN4_ACTIVE, str(ws_a), ["任务进行中"]))

    # Companion files for CN1: todo progress, plan, child-dir tool result
    (cn_cfg / "tasks" / S_CN1).mkdir(parents=True, exist_ok=True)
    (cn_cfg / "tasks" / S_CN1 / "1.json").write_text(json.dumps({"todos": [{"content": "步骤一", "status": "completed"}]}, ensure_ascii=False), encoding="utf-8")
    (cn_cfg / "plans" / S_CN1).mkdir(parents=True, exist_ok=True)
    (cn_cfg / "plans" / S_CN1 / "plan.md").write_text("# 计划\n1. 步骤一\n", encoding="utf-8")
    child = cn_cfg / "projects" / workspace_key_candidates(str(ws_a))[0] / S_CN1
    child.mkdir(parents=True, exist_ok=True)
    (child / "tool-result-1.txt").write_text("tool output", encoding="utf-8")

    # ---------------- AI database ----------------
    con = sqlite3.connect(ai.db_path)
    con.executescript(SCHEMA)
    # AI1: model kimi-k3.2-flash (absent on CN, same family kimi-k2.5 exists there)
    _insert_session(
        con, id=S_AI1, cwd=str(ws_c), user_id=AI_UID, title="Synthetic AI session one", status="completed",
        created_at=now - 60000, updated_at=now - 1500, last_activity_at=now - 1500, deleted_at=None,
        is_playground=0, model="kimi-k3.2-flash", context_window=256000, transport="local", unread=0,
    )
    # AI2: unknown model -> falls back to target default (hy4flash-free)
    _insert_session(
        con, id=S_AI2, cwd=str(ws_c), user_id=AI_UID, title="Synthetic AI session two", status="completed",
        created_at=now - 50000, updated_at=now - 2500, last_activity_at=now - 2500, deleted_at=None,
        is_playground=0, model="ai-only-unknown-model", context_window=300000, transport="local", unread=0,
    )
    con.execute("INSERT INTO session_usage (session_id, used, size, updated_at) VALUES (?,?,?,?)", (S_AI1, 7, 1024, now - 1500))
    con.commit()
    con.close()
    write_transcript(ai_cfg, S_AI1, str(ws_c), build_transcript(S_AI1, str(ws_c), ["Please summarise Gamma results"]))
    write_transcript(ai_cfg, S_AI2, str(ws_c), build_transcript(S_AI2, str(ws_c), ["Draft the Gamma abstract"]))

    # ---------------- Skills ----------------
    sk = cn_cfg / "skills" / "合成技能"
    (sk / "scripts").mkdir(parents=True, exist_ok=True)
    (sk / "SKILL.md").write_text("---\nname: 合成技能\ndescription: synthetic demo skill\n---\n\n# 合成技能\n", encoding="utf-8")
    (sk / "scripts" / "run.py").write_text("print('hello skill')\n", encoding="utf-8")
    bad = ai_cfg / "skills" / "残缺技能"
    bad.mkdir(parents=True, exist_ok=True)
    (bad / "README.txt").write_text("no SKILL.md here", encoding="utf-8")
    old = profiles["ai-clone"].config_dir
    Path(old, "skills", "合成技能").mkdir(parents=True, exist_ok=True)
    (Path(old) / "skills" / "合成技能" / "SKILL.md").write_text("---\nname: 合成技能\ndescription: old\n---\nold\n", encoding="utf-8")

    meta = {"ws_a": ws_a, "ws_b": ws_b, "ws_c": ws_c, "ws_missing": ws_missing, "now": now}
    return profiles, meta


# ---------------------------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------------------------
def test_model_mapping_unit():
    print("== 1. 模型映射单元测试 ==")
    cn_cat = {m["id"]: m for m in CN_MODELS}
    ai_cat = {m["id"]: m for m in AI_MODELS}
    mid, cw, _ = resolve_model_for_target("shared-model", ai_cat)
    assert mid == "shared-model" and cw == 128000, (mid, cw)
    mid, cw, _ = resolve_model_for_target("kimi-k3.2-flash", cn_cat)
    assert mid == "kimi-k2.5" and cw == 128000, (mid, cw)
    mid, cw, _ = resolve_model_for_target("ai-only-unknown-model", cn_cat)
    assert mid == "hy4flash-free" and cw == 200000, (mid, cw)
    mid, cw, _ = resolve_model_for_target("cn-only-model", ai_cat)
    assert mid == "hy4flash-free" and cw == 200000, (mid, cw)
    mid, cw, _ = resolve_model_for_target(None, ai_cat)
    assert mid is None and cw is None
    alias_cat = {"m-new": {"id": "m-new", "aliases": ["old-model"], "contextWindow": {"defaultLength": 1000}}}
    mid, cw, _ = resolve_model_for_target("old-model", alias_cat)
    assert mid == "m-new" and cw == 1000
    mid, cw, _ = resolve_model_for_target("whatever", {})
    assert mid == "whatever" and cw is None
    print("  同 ID 保留 / 同族映射 / 默认回退 / 别名映射 / 空目录 全部通过")


def test_jsonl_merge_unit():
    print("== 2. 分叉合并单元测试（纯合成） ==")
    sid = S_CN1
    cwd = "C:/synthetic/workspace/alpha"
    prefix = build_transcript(sid, cwd, ["共同的第一轮"])
    objs, _, err = parse_jsonl_text(prefix)
    assert not err
    last_id = next(o["id"] for o in reversed(objs) if o.get("id"))
    recs_a, _ = _turn(sid, cwd, "branch-a", "分支A：继续完成任务A", 1800000100000, last_id)
    recs_b, _ = _turn(sid, cwd, "branch-b", "分支B：换账号继续完成任务B", 1800000200000, last_id)
    text_a = prefix + "\n".join(json.dumps(x, ensure_ascii=False) for x in recs_a) + "\n"
    text_b = prefix + "\n".join(json.dumps(x, ensure_ascii=False) for x in recs_b) + "\n"
    merged, info = merge_transcripts([(text_a, None), (text_b, None)], sid, dst_plans_dir=None)
    assert merged is not None, info
    ok, verr = validate_transcript_text(merged)
    assert ok, verr
    merged_objs = [json.loads(line) for line in merged.splitlines() if line.strip()]
    ids = [o["id"] for o in merged_objs if o.get("id")]
    assert len(ids) == len(set(ids)), "duplicate ids"
    joined = "\n".join(json.dumps(o, ensure_ascii=False) for o in merged_objs)
    assert "分支A" in joined and "分支B" in joined, "a branch was lost"
    idx_a = next(i for i, o in enumerate(merged_objs) if o.get("id") == "user-branch-a")
    idx_b = next(i for i, o in enumerate(merged_objs) if o.get("id") == "user-branch-b")
    assert idx_a < idx_b
    # tip walk reaches every chain node
    by_id = {o["id"]: o for o in merged_objs if o.get("id")}
    chain_nodes = {o["id"] for o in merged_objs if o.get("id") and o.get("type") in ("message", "reasoning", "function_call", "function_call_result")}
    walked, cur = set(), merged_objs[-1]["id"]
    while cur and cur not in walked:
        walked.add(cur)
        cur = by_id[cur].get("parentId")
    assert not (chain_nodes - walked), f"unreachable chain nodes: {chain_nodes - walked}"
    # idempotent
    merged2, _ = merge_transcripts([(merged, None), (merged, None)], sid, dst_plans_dir=None)
    assert merged2 == merged
    # interior corruption rejected
    bad = merged.replace('"type": "message"', "BROKEN LINE", 1)
    m3, info3 = merge_transcripts([(bad, None)], sid, dst_plans_dir=None)
    assert m3 is None and not info3["ok"]
    # orphan tool result rejected (callId no longer matches its function_call -> 11148 class)
    unpaired = merged.replace('"callId": "call-req-1111-0"', '"callId": "call-orphan"', 1)
    ok_u, err_u = validate_transcript_text(unpaired)
    assert not ok_u and "11148" in (err_u or ""), err_u
    # duplicate tool call rejected (-> 11149 class)
    dup_call = json.dumps(
        {"id": "fc-dup", "type": "function_call", "name": "Read", "callId": "call-req-1111-0", "arguments": "{}"},
        ensure_ascii=False,
    )
    ok_d, err_d = validate_transcript_text(merged + dup_call + "\n")
    assert not ok_d and "11149" in (err_d or ""), err_d
    print(f"  合并 {len(merged_objs)} 条记录：双分支保留 + 单链可达 + 幂等 + 损坏/未配对拒绝 ✓")


def test_four_way_sync(tmp: Path, profiles: dict[str, InstanceProfile], meta: dict):
    print("== 3. 四端同步 / 登录态 / 模型映射 / Skills / 体检修复 ==")
    cfg = {
        "cross_brand": True,
        "sync_skills": True,
        "sync_user_config": True,
        "cross_brand_identity": False,
        "auto_daemon": False,
        "sync_interval_sec": 20,
        "repair_missing_cwd": True,
    }
    engine = SyncEngine(profiles=profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
    rt = {k: {"running": False} for k in profiles}

    # 3a. clone bootstrap
    r1 = engine.ensure_clone_ready("cn-clone", runtime=rt)
    r2 = engine.ensure_clone_ready("ai-clone", runtime=rt)
    assert r1["sync"] and r2["sync"]
    for clone_key, orig_key in (("cn-clone", "cn-main"), ("ai-clone", "ai-main")):
        c, o = profiles[clone_key], profiles[orig_key]
        assert os.path.isfile(c.db_path)
        assert sha256_file(os.path.join(c.config_dir, "keyblob")) == sha256_file(os.path.join(o.config_dir, "keyblob"))
        assert Path(c.config_dir, "device-id").read_bytes() == Path(o.config_dir, "device-id").read_bytes()
        assert Path(c.config_dir, "settings.json").is_file()
        from wbms.profiles import clone_auth_target_path

        c_auth = clone_auth_target_path(c)
        assert Path(c_auth).is_file(), f"{clone_key} credential not seeded at {c_auth}"
        if c.brand == "cn":
            assert Path(c_auth + ".migrated").is_file()
    print("  分身初始化：DB 种子 / keyblob / device-id / 设置 / 登录凭证（各实例自己的路径）对齐 ✓")

    # 3b. full sync
    rep = engine.sync_all(reason="synthetic-4way", force_full=True, runtime=rt)
    assert not rep["errors"], rep["errors"]
    print("  sync report:", {k: v for k, v in rep["sessions"].items() if k != "per_target"})
    print("  model mappings:", json.dumps(rep.get("model_mappings", {}), ensure_ascii=False))

    expected_ids = {S_CN1, S_CN2, S_CN4_ACTIVE, S_AI1, S_AI2}
    for key, p in profiles.items():
        ok, msg = integrity_check(p.db_path, full=True)
        assert ok, f"{key} db integrity failed: {msg}"
        uid = get_uid(p)
        con = sqlite3.connect(p.db_path)
        con.row_factory = sqlite3.Row
        rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM sessions WHERE deleted_at IS NULL")}
        con.close()
        assert set(rows) == expected_ids, f"{key} session set mismatch: missing={expected_ids - set(rows)}, extra={set(rows) - expected_ids}"
        assert S_CN3_DELETED not in rows
        for sid, r in rows.items():
            assert r["user_id"] == uid, f"{key} {sid} uid {r['user_id']} != {uid}"
            assert r["transport"] == "local"
            assert r["project_id"] is None and r["buddy_snapshot_id"] is None and r["buddy_binding_json"] is None
            assert os.path.isdir(r["cwd"]), f"{key} {sid} cwd missing: {r['cwd']}"
            tp = os.path.join(p.projects_dir, workspace_key_candidates(r["cwd"])[0], f"{sid}.jsonl")
            assert os.path.isfile(tp), f"{key} transcript missing: {tp}"
            okv, verr = validate_transcript_text(Path(tp).read_text(encoding="utf-8"))
            assert okv, f"{key} {sid} invalid transcript: {verr}"
        assert rows[S_CN4_ACTIVE]["status"] == "completed", rows[S_CN4_ACTIVE]["status"]
        # repaired cwd via space's create_folder_path
        assert Path(rows[S_CN2]["cwd"]).resolve() == Path(meta["ws_b"]).resolve(), rows[S_CN2]["cwd"]
    print(f"  四端会话集合一致（{len(expected_ids)} 个，已删除会话未传播），uid/transport/cloud 字段全部规范，正文校验通过 ✓")

    # model mapping results
    con = sqlite3.connect(profiles["cn-main"].db_path)
    r = con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI1,)).fetchone()
    assert r == ("kimi-k2.5", 128000), r
    r = con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI2,)).fetchone()
    assert r == ("hy4flash-free", 200000), r
    r = con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_CN1,)).fetchone()
    assert r == ("shared-model", 128000), r
    con.close()
    con = sqlite3.connect(profiles["ai-main"].db_path)
    r = con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_CN2,)).fetchone()
    assert r == ("hy4flash-free", 200000), r
    r = con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI1,)).fetchone()
    assert r == ("kimi-k3.2-flash", 256000), r
    con.close()
    # A mirrored copy from CN must never overwrite the native model of AI's own sessions,
    # and the AI clone must keep the same model as the AI original (not CN's mapped one).
    for key in ("ai-main", "ai-clone"):
        con = sqlite3.connect(profiles[key].db_path)
        assert con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI1,)).fetchone() == ("kimi-k3.2-flash", 256000), key
        assert con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI2,)).fetchone() == ("ai-only-unknown-model", 300000), key
        con.close()
    for key in ("cn-main", "cn-clone"):
        con = sqlite3.connect(profiles[key].db_path)
        assert con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI1,)).fetchone() == ("kimi-k2.5", 128000), key
        assert con.execute("SELECT model, context_window FROM sessions WHERE id=?", (S_AI2,)).fetchone() == ("hy4flash-free", 200000), key
        con.close()
    # Mapping must be stable across repeated syncs (no round-trip drift)
    rep_again = engine.sync_all(reason="synthetic-idempotent", force_full=True, runtime=rt)
    assert not rep_again["errors"], rep_again["errors"]
    assert rep_again["sessions"].get("sessions_written", 0) == 0, rep_again["sessions"]
    print("  模型映射：同 ID 保留 / kimi-k3.2-flash→kimi-k2.5 / 不可用→目标默认 hy4flash-free（含 context_window）✓")
    print("  原账号模型不被镜像副本回写覆盖，克隆与原版模型一致，重复同步无漂移（写入 0 项）✓")

    # transcripts identical across 4 instances + companions present
    for sid in (S_CN1, S_CN2, S_AI1):
        hashes = set()
        for key, p in profiles.items():
            con = sqlite3.connect(p.db_path)
            cwd = con.execute("SELECT cwd FROM sessions WHERE id=?", (sid,)).fetchone()[0]
            con.close()
            tp = Path(p.projects_dir) / workspace_key_candidates(cwd)[0] / f"{sid}.jsonl"
            hashes.add(hashlib.sha256(tp.read_bytes()).hexdigest())
            if sid == S_CN1:
                assert (Path(p.config_dir) / "tasks" / sid / "1.json").is_file(), f"{key} missing todo"
                assert (Path(p.config_dir) / "plans" / sid / "plan.md").is_file(), f"{key} missing plan"
                assert (Path(p.projects_dir) / workspace_key_candidates(cwd)[0] / sid / "tool-result-1.txt").is_file(), f"{key} missing child file"
        assert len(hashes) == 1, f"{sid} transcripts differ across instances"
    print("  四端正文 SHA-256 完全一致；Todo(tasks)/plans/子代理工具结果 配套文件同步到全部实例 ✓")

    # skills
    sk_rep = rep["skills"]
    print("  skills report:", sk_rep)
    assert sk_rep.get("verify_failures", 0) == 0
    for key, p in profiles.items():
        d = Path(p.skills_dir) / "合成技能"
        assert (d / "SKILL.md").is_file() and (d / "scripts" / "run.py").is_file(), f"{key} skill not synced"
        assert (d / "scripts" / "run.py").read_text(encoding="utf-8") == "print('hello skill')\n"
        if key != "ai-main":
            assert not (Path(p.skills_dir) / "残缺技能").exists(), f"{key} broken skill propagated"
    assert (Path(profiles["ai-main"].skills_dir) / "残缺技能").exists(), "own broken folder must be left untouched"
    backups = list((tmp / "appdata" / "backups" / "skills").glob("*/*/skills/合成技能/SKILL.md"))
    assert backups, "skill backup not found"
    print(f"  Skills：4 端 SHA-256 校验一致，残缺技能被拦截，覆盖前备份 {len(backups)} 份 ✓")

    # health audit
    for key, p in profiles.items():
        aud = audit_profile(engine, p)
        assert not aud["issues"], f"{key} audit issues: {json.dumps(aud['issues'], ensure_ascii=False)[:400]}"
        assert aud["db_ok"]
    print("  四端体检：0 问题 ✓")

    # 3c. fork continuation across instances
    sid = S_CN1
    p_cn_clone, p_ai_main = profiles["cn-clone"], profiles["ai-main"]
    con = sqlite3.connect(p_cn_clone.db_path)
    cwd = con.execute("SELECT cwd FROM sessions WHERE id=?", (sid,)).fetchone()[0]
    con.close()
    key = workspace_key_candidates(cwd)[0]
    fp_clone = Path(p_cn_clone.projects_dir) / key / f"{sid}.jsonl"
    fp_ai = Path(p_ai_main.projects_dir) / key / f"{sid}.jsonl"
    base_text = fp_clone.read_text(encoding="utf-8")
    now_ms = int(time.time() * 1000)
    fp_clone.write_text(append_turn("模拟：国内分身继续做步骤A", sid, cwd, "sim-a", now_ms, base_text), encoding="utf-8")
    fp_ai.write_text(append_turn("模拟：国际原版继续做步骤B", sid, cwd, "sim-b", now_ms + 5000, base_text), encoding="utf-8")
    con = sqlite3.connect(p_ai_main.db_path)
    con.execute("UPDATE sessions SET updated_at=updated_at+10000, title='合成会话·国内甲（已续做）' WHERE id=?", (sid,))
    con.commit()
    con.close()
    rep2 = engine.sync_all(reason="synthetic-fork", runtime=rt)
    assert not rep2["errors"], rep2["errors"]
    texts = []
    for key2, p in profiles.items():
        txt = (Path(p.projects_dir) / key / f"{sid}.jsonl").read_text(encoding="utf-8")
        okv, verr = validate_transcript_text(txt)
        assert okv, f"{key2} merged invalid: {verr}"
        assert "模拟：国内分身继续做步骤A" in txt and "模拟：国际原版继续做步骤B" in txt, f"{key2} lost a branch"
        texts.append(txt)
        con = sqlite3.connect(p.db_path)
        t = con.execute("SELECT title FROM sessions WHERE id=?", (sid,)).fetchone()[0]
        con.close()
        assert "已续做" in (t or ""), f"{key2} title not updated: {t}"
    assert len({hashlib.sha256(t.encode()).hexdigest() for t in texts}) == 1
    print("  分叉续聊合并：国内分身步骤A + 国际原版步骤B 均保留，四端收敛为同一份合法正文，标题同步 ✓")

    # 3d. corrupt one copy + wrong uid -> audit -> repair
    p_cn = profiles["cn-main"]
    tp = Path(p_cn.projects_dir) / key / f"{sid}.jsonl"
    tp.write_text(tp.read_text(encoding="utf-8").replace('"type": "message"', "BROKEN", 1), encoding="utf-8")
    con = sqlite3.connect(p_cn.db_path)
    con.execute("UPDATE sessions SET user_id='wrong-uid' WHERE id=?", (sid,))
    con.commit()
    con.close()
    aud_bad = audit_profile(engine, p_cn)
    codes = {c for i in aud_bad["issues"] for c in i["codes"]}
    assert "transcript_invalid" in codes and "uid_mismatch" in codes, codes
    rr = repair_profile(engine, p_cn, audit=aud_bad, other_profiles=[profiles["cn-clone"]], log=log)
    print("  repair:", rr["repaired"], "repaired,", len(rr["unrepaired"]), "unrepaired")
    aud_after = audit_profile(engine, p_cn)
    assert not aud_after["issues"], f"issues remain after repair: {aud_after['issues']}"
    print("  体检修复：破坏的 JSONL + 错误 user_id 自动修复并通过体检 ✓")


def test_account_vault():
    print("== 4. 账号库：各实例账号独立、自动收录、一键切换 ==")
    from wbms import accounts
    from wbms.profiles import auth_file_path

    tmp = Path(tempfile.mkdtemp(prefix="wbms_vault_"))
    try:
        profiles, _meta = build_fixture(tmp)
        cfg = {
            "cross_brand": True, "sync_skills": False, "sync_user_config": True, "cross_brand_identity": False,
            "auto_daemon": False, "sync_interval_sec": 20, "repair_missing_cwd": True, "auth_mode": "independent",
        }
        engine = SyncEngine(profiles=profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
        rt = {k: {"running": False} for k in profiles}
        cn_main, cn_clone = profiles["cn-main"], profiles["cn-clone"]

        def write_identity(p, uid, nick, token):
            """Write a realistic credential JSON + account snapshot for an instance."""
            v2 = Path(auth_file_path(p))
            v2.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "account": {"uid": uid, "uin": "1000" + uid[-4:], "nickname": {"$wbEncrypted": 1}},
                "auth": {"accessToken": token, "refreshToken": token + "-r", "expiresAt": 1829812468220, "refreshExpiresAt": 1829812468220},
                "accounts": [{"uid": uid}],
                "allAccounts": [{"uid": uid}],
            }
            v2.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            snap = Path(p.config_dir) / "storage" / "skeleton" / "account-snapshot.json"
            snap.parent.mkdir(parents=True, exist_ok=True)
            snap.write_text(
                json.dumps({"primary": {"version": 1, "uid": uid, "nickname": nick, "type": "personal"}}, ensure_ascii=False),
                encoding="utf-8",
            )

        write_identity(cn_main, CN_UID, "合成用户甲", "tok-A")
        write_identity(profiles["ai-main"], AI_UID, "合成用户乙", "tok-AI")

        # fresh clone is seeded with the original's account as its starting point
        engine.ensure_clone_ready("cn-clone", runtime=rt)
        assert accounts.current_identity(cn_clone)["uid"] == CN_UID
        accs = {a["uid"]: a for a in accounts.list_accounts("cn")}
        assert CN_UID in accs and accs[CN_UID]["nickname"] == "合成用户甲", accs
        orig_auth_bytes = Path(auth_file_path(cn_main)).read_bytes()

        # --- the reported bug: log out in the clone, then log into a NEW account there ---
        v2_clone = Path(auth_file_path(cn_clone))
        v2_clone.unlink()
        (v2_clone.parent / (v2_clone.name + ".logged-out")).write_text("2026-12-26T09:00:00.000Z", encoding="utf-8")
        rt_now = {k: {"running": False} for k in profiles}
        engine.sync_all(reason="after-clone-logout", force_full=True, runtime=rt_now)
        assert accounts.current_identity(cn_clone)["logged_out"] is True
        assert accounts.current_identity(cn_main)["uid"] == CN_UID, "original must stay logged in"
        assert Path(auth_file_path(cn_main)).read_bytes() == orig_auth_bytes, "original credential was modified!"

        NEW_UID = "99999999-9999-4999-8999-999999999999"
        write_identity(cn_clone, NEW_UID, "小号新账号", "tok-B")
        with contextlib.suppress(OSError):
            (v2_clone.parent / (v2_clone.name + ".logged-out")).unlink()
        engine.sync_all(reason="after-clone-new-login", force_full=True, runtime=rt_now)
        assert accounts.current_identity(cn_main)["uid"] == CN_UID, "original was dragged to the new account!"
        assert accounts.current_identity(cn_clone)["uid"] == NEW_UID
        assert Path(auth_file_path(cn_main)).read_bytes() == orig_auth_bytes
        accs = {a["uid"]: a for a in accounts.list_accounts("cn")}
        assert CN_UID in accs and NEW_UID in accs, accs.keys()
        assert accs[NEW_UID]["nickname"] == "小号新账号"
        usage = accounts.usage_map(profiles)
        assert usage.get(CN_UID) == ["cn-main"] and usage.get(NEW_UID) == ["cn-clone"], usage
        print("  分身退出并登录新账号后：原版保持旧账号，分身使用新账号，凭证不再互相同步 ✓")

        # "初始化/修复环境" must not reset the clone's own account
        engine.ensure_clone_ready("cn-clone", runtime=rt_now)
        assert accounts.current_identity(cn_clone)["uid"] == NEW_UID, "ensure_clone_ready overwrote clone account"
        print("  「初始化/修复环境」不会把分身账号重置回原版账号 ✓")

        # switch the clone back to the old account via the vault, then to the new one again
        res = accounts.apply_account(cn_clone, CN_UID, backup_root=engine.backups_root, log=log)
        assert res["uid"] == CN_UID and accounts.current_identity(cn_clone)["uid"] == CN_UID
        assert Path(auth_file_path(cn_clone)).read_bytes() == orig_auth_bytes
        accounts.apply_account(cn_clone, NEW_UID, backup_root=engine.backups_root, log=log)
        assert accounts.current_identity(cn_clone)["uid"] == NEW_UID
        assert accounts.current_identity(cn_clone)["nickname"] == "小号新账号"
        print("  账号库一键切换：分身 新账号 ↔ 旧账号 切换成功，凭证与账号快照同步写入 ✓")

        # logged-out instance: never captured; applying a vault account clears the marker
        v2_clone.unlink()
        (v2_clone.parent / (v2_clone.name + ".logged-out")).write_text("x", encoding="utf-8")
        assert accounts.capture_profile(cn_clone, log=log) is None, "logged-out instance must not be captured"
        accounts.apply_account(cn_clone, NEW_UID, backup_root=engine.backups_root, log=log)
        assert not (v2_clone.parent / (v2_clone.name + ".logged-out")).exists()
        assert (v2_clone.parent / (v2_clone.name + ".migrated")).is_file()
        assert accounts.current_identity(cn_clone)["uid"] == NEW_UID
        print("  已退出登录的实例：不会被收录；从账号库切换后自动清除登出标记并恢复登录 ✓")

        # the original can be switched too, and an unknown account raises a clear error
        accounts.apply_account(cn_main, NEW_UID, backup_root=engine.backups_root, log=log)
        assert accounts.current_identity(cn_main)["uid"] == NEW_UID
        accounts.apply_account(cn_main, CN_UID, backup_root=engine.backups_root, log=log)
        assert accounts.current_identity(cn_main)["uid"] == CN_UID
        try:
            accounts.apply_account(cn_main, "no-such-uid", log=log)
            raise AssertionError("expected AccountError")
        except accounts.AccountError:
            pass
        print("  原版同样可切换；未知账号给出明确报错 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ai_home_isolation():
    print("== 5. 国际版（5.12.x 全局凭证）：分身独立 home，主号与分身可同时不同账号 ==")
    from wbms import accounts
    from wbms.launcher import build_launch_spec
    from wbms.profiles import (
        auth_file_path,
        clone_auth_target_path,
        get_uid,
        isolated_home_dir,
    )

    tmp = Path(tempfile.mkdtemp(prefix="wbms_aihome_"))
    try:
        profiles, _meta = build_fixture(tmp)
        cfg = {
            "cross_brand": True, "sync_skills": False, "sync_user_config": True, "cross_brand_identity": False,
            "auto_daemon": False, "sync_interval_sec": 20, "repair_missing_cwd": True, "auth_mode": "independent",
        }
        engine = SyncEngine(profiles=profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
        rt = {k: {"running": False} for k in profiles}
        ai_main, ai_clone = profiles["ai-main"], profiles["ai-clone"]

        def write_identity(p, uid, nick, token):
            fp = Path(auth_file_path(p))
            fp.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "account": {"uid": uid, "uin": "2000" + uid[-4:], "nickname": {"$wbEncrypted": 1}},
                "auth": {"accessToken": token, "refreshToken": token + "-r", "expiresAt": 1829812468220, "refreshExpiresAt": 1829812468220},
                "accounts": [{"uid": uid}], "allAccounts": [{"uid": uid}],
            }
            fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            snap = Path(p.config_dir) / "storage" / "skeleton" / "account-snapshot.json"
            snap.parent.mkdir(parents=True, exist_ok=True)
            snap.write_text(
                json.dumps({"primary": {"version": 1, "uid": uid, "nickname": nick, "type": "personal"}}, ensure_ascii=False),
                encoding="utf-8",
            )

        write_identity(ai_main, AI_UID, "合成用户乙", "tok-AI")
        main_auth = Path(auth_file_path(ai_main))
        assert "CodeBuddyExtension" in str(main_auth), main_auth
        main_bytes = main_auth.read_bytes()

        # AI clone uses an isolated home; its credential path is inside that home, not the global one
        clone_home = isolated_home_dir(ai_clone)
        assert clone_home and Path(clone_auth_target_path(ai_clone)).is_relative_to(Path(clone_home))
        assert Path(auth_file_path(ai_clone)) == Path(clone_auth_target_path(ai_clone))
        assert Path(auth_file_path(ai_clone)) != main_auth

        # fresh AI clone is seeded with the original's account at its own isolated path
        engine.ensure_clone_ready("ai-clone", runtime=rt)
        clone_auth = Path(auth_file_path(ai_clone))
        assert clone_auth.is_file() and clone_auth.read_bytes() == main_bytes
        assert get_uid(ai_main) == AI_UID and get_uid(ai_clone) == AI_UID
        assert accounts.current_identity(ai_clone)["uid"] == AI_UID

        # AI clone logs out and logs into a NEW account at its own path
        clone_auth.unlink()
        (clone_auth.parent / (clone_auth.name + ".logged-out")).write_text("x", encoding="utf-8")
        engine.sync_all(reason="ai-clone-logout", force_full=True, runtime=rt)
        assert accounts.current_identity(ai_clone)["logged_out"] is True
        assert get_uid(ai_main) == AI_UID and main_auth.read_bytes() == main_bytes
        NEW_UID = "88888888-8888-4888-8888-888888888888"
        write_identity(ai_clone, NEW_UID, "国际小号", "tok-AI-B")
        with contextlib.suppress(OSError):
            (clone_auth.parent / (clone_auth.name + ".logged-out")).unlink()
        engine.sync_all(reason="ai-clone-new-login", force_full=True, runtime=rt)
        assert get_uid(ai_main) == AI_UID and main_auth.read_bytes() == main_bytes, "AI original must stay on its account"
        assert get_uid(ai_clone) == NEW_UID, "AI clone must be on the new account"
        accs = {a["uid"]: a for a in accounts.list_accounts("ai")}
        assert AI_UID in accs and NEW_UID in accs and accs[NEW_UID]["nickname"] == "国际小号"
        usage = accounts.usage_map(profiles)
        assert usage.get(AI_UID) == ["ai-main"] and usage.get(NEW_UID) == ["ai-clone"], usage

        # "初始化/修复环境" keeps the clone's own account
        engine.ensure_clone_ready("ai-clone", runtime=rt)
        assert get_uid(ai_clone) == NEW_UID and main_auth.read_bytes() == main_bytes

        # switching the AI clone back and forth via the vault writes to its isolated path only
        accounts.apply_account(ai_clone, AI_UID, backup_root=engine.backups_root, log=log)
        assert clone_auth.read_bytes() == main_bytes and get_uid(ai_clone) == AI_UID
        accounts.apply_account(ai_clone, NEW_UID, backup_root=engine.backups_root, log=log)
        assert get_uid(ai_clone) == NEW_UID and get_uid(ai_main) == AI_UID and main_auth.read_bytes() == main_bytes

        # launch spec: AI clone gets its own USERPROFILE/HOME; CN clone and originals keep the real one
        _argv, env_ai_clone, _cwd = build_launch_spec(ai_clone)
        assert env_ai_clone.get("USERPROFILE") == clone_home and env_ai_clone.get("HOME") == clone_home, env_ai_clone.get("USERPROFILE")
        _argv, env_cn_clone, _cwd = build_launch_spec(profiles["cn-clone"])
        assert env_cn_clone.get("USERPROFILE") == os.environ.get("USERPROFILE"), "CN clone must keep the real USERPROFILE"
        _argv, env_ai_main, _cwd = build_launch_spec(ai_main)
        assert env_ai_main.get("USERPROFILE") == os.environ.get("USERPROFILE"), "AI original must keep the real USERPROFILE"
        print("  国际分身使用独立 home 凭证（<分身目录>\\home\\AppData\\...\\auth\\*.info），原版仍读全局凭证 ✓")
        print("  国际分身退出并登录新账号：原版保持旧账号，分身使用新账号；账号库收录两者并可一键互换 ✓")
        print("  启动参数：仅国际分身注入 USERPROFILE/HOME，国内分身与原版不受影响 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_deletion_propagation_and_manual_mode():
    print("== 6. 删除同步（一端删除 → 四端同步删除）与手动同步模式 ==")
    from wbms.daemon import SyncDaemon

    tmp = Path(tempfile.mkdtemp(prefix="wbms_del_"))
    try:
        profiles, _meta = build_fixture(tmp)
        cfg = {
            "cross_brand": True, "sync_skills": False, "sync_user_config": False, "cross_brand_identity": False,
            "auto_daemon": True, "sync_mode": "manual", "sync_interval_sec": 20, "repair_missing_cwd": True,
        }
        engine = SyncEngine(profiles=profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
        rt = {k: {"running": False} for k in profiles}
        engine.ensure_clone_ready("cn-clone", runtime=rt)
        engine.ensure_clone_ready("ai-clone", runtime=rt)
        rep = engine.sync_all(reason="seed", force_full=True, runtime=rt)
        assert not rep["errors"], rep["errors"]

        def row_state(sid):
            out = {}
            for k, p in profiles.items():
                con = sqlite3.connect(p.db_path)
                r = con.execute("SELECT deleted_at, title, updated_at FROM sessions WHERE id=?", (sid,)).fetchone()
                con.close()
                out[k] = r
            return out

        # --- 1) deletion on one instance propagates to all others ---
        del_at = int(time.time() * 1000) + 5000
        con = sqlite3.connect(profiles["cn-clone"].db_path)
        con.execute("UPDATE sessions SET deleted_at=? WHERE id=?", (del_at, S_CN4_ACTIVE))
        con.commit()
        con.close()
        rep2 = engine.sync_all(reason="after-delete", force_full=True, runtime=rt)
        assert not rep2["errors"], rep2["errors"]
        assert rep2["sessions"].get("deleted", 0) >= 3, rep2["sessions"]
        for k, r in row_state(S_CN4_ACTIVE).items():
            assert r is not None and r[0] == del_at, f"{k} deletion not propagated: {r}"
        for k, p in profiles.items():
            con = sqlite3.connect(p.db_path)
            n = con.execute("SELECT COUNT(*) FROM sessions WHERE id=? AND deleted_at IS NULL", (S_CN4_ACTIVE,)).fetchone()[0]
            con.close()
            assert n == 0, f"{k} still shows deleted session"
        print("  国内分身删除会话 → 下次同步后四端全部软删除（deleted_at 一致，不再出现在列表）✓")

        # --- 2) a live copy continued AFTER the deletion wins (no accidental delete) ---
        del_at2 = int(time.time() * 1000) + 10000
        con = sqlite3.connect(profiles["ai-main"].db_path)
        con.execute("UPDATE sessions SET deleted_at=? WHERE id=?", (del_at2, S_CN2))
        con.commit()
        con.close()
        newer = del_at2 + 60000
        con = sqlite3.connect(profiles["cn-clone"].db_path)
        con.execute("UPDATE sessions SET updated_at=?, last_activity_at=?, title='删除后另一端继续' WHERE id=?", (newer, newer, S_CN2))
        con.commit()
        con.close()
        rep3 = engine.sync_all(reason="after-delete-but-continued", force_full=True, runtime=rt)
        assert not rep3["errors"], rep3["errors"]
        for k, r in row_state(S_CN2).items():
            assert r is not None and r[0] is None, f"{k} wrongly deleted: {r}"
            assert r[1] == "删除后另一端继续", f"{k} title not synced: {r}"
        print("  删除后另一端又继续聊过（更新时间更新）→ 以较新续聊为准，四端保留并恢复可见 ✓")

        # --- 3) manual sync mode: daemon never auto-syncs, but explicit sync works ---
        d_manual = SyncDaemon(engine, {"sync_mode": "manual", "auto_daemon": True, "sync_interval_sec": 10})
        assert d_manual._auto_enabled() is False
        d_auto = SyncDaemon(engine, {"sync_mode": "auto", "auto_daemon": True, "sync_interval_sec": 10})
        assert d_auto._auto_enabled() is True
        d_off = SyncDaemon(engine, {"sync_mode": "auto", "auto_daemon": False, "sync_interval_sec": 10})
        assert d_off._auto_enabled() is False
        rep4 = d_manual.sync_now("手动同步信息", force_full=True, runtime={k: {"running": False} for k in profiles})
        assert not rep4["errors"], rep4["errors"]
        print("  同步方式默认手动：守护不自动触发（auto/manual 开关判定正确），手动调用可正常全量同步 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_foreign_user_folder_and_incremental():
    """Chats from another machine/user folder (empty cwd, foreign uid, transcript outside
    projects_dir) must sync completely; subsequent runs must take the incremental fast path.
    """
    print("== 7. 他人电脑/用户文件夹聊天完整同步 + 增量缓存/增量备份 ==")
    from wbms.backup_store import list_backups

    tmp = Path(tempfile.mkdtemp(prefix="wbms_foreign_"))
    try:
        profiles, _meta = build_fixture(tmp)
        cfg = {
            "cross_brand": True, "sync_skills": False, "sync_user_config": False,
            "cross_brand_identity": False, "auto_daemon": False, "sync_interval_sec": 20,
            "repair_missing_cwd": True, "auth_mode": "independent", "incremental_sync": True,
        }
        engine = SyncEngine(profiles=profiles, base_dir=str(tmp / "appdata"), log_cb=log, config=cfg)
        rt = {k: {"running": False} for k in profiles}
        engine.ensure_clone_ready("cn-clone", runtime=rt)
        engine.ensure_clone_ready("ai-clone", runtime=rt)

        foreign_uid = "foreign-pc-account-xyz"
        sid = "f0000000-0000-4000-8000-000000000001"
        cn_cfg = Path(profiles["cn-main"].config_dir)
        now = int(time.time() * 1000)
        con = sqlite3.connect(profiles["cn-main"].db_path)
        _insert_session(
            con,
            id=sid, cwd="", user_id=foreign_uid,
            title="他人电脑用户文件夹下的聊天", status="completed",
            created_at=now - 5000, updated_at=now - 1000, last_activity_at=now - 1000,
            deleted_at=None, transport="local",
        )
        con.commit()
        con.close()
        # Transcript landed in a user folder outside projects_dir
        udir = cn_cfg / "user-folder-chats"
        udir.mkdir(parents=True, exist_ok=True)
        text = build_transcript(sid, "", ["这是在他人在另一台电脑上用户文件夹里产生的聊天"])
        (udir / f"{sid}.jsonl").write_text(text, encoding="utf-8")
        assert engine._locate_session_transcripts(profiles["cn-main"], sid, "")[0]["main_path"].endswith(f"{sid}.jsonl")

        rep1 = engine.sync_all(reason="foreign-first", force_full=True, runtime=rt)
        assert not rep1["errors"], rep1["errors"]
        for key, p in profiles.items():
            c = sqlite3.connect(p.db_path)
            row = c.execute("SELECT title, user_id, cwd FROM sessions WHERE id=?", (sid,)).fetchone()
            c.close()
            assert row is not None and row[0] == "他人电脑用户文件夹下的聊天", f"{key}: missing foreign session"
            assert row[1], f"{key}: user_id must be mapped to a real account"
            assert row[2], f"{key}: missing cwd must be repaired"
            locs = engine._locate_session_transcripts(p, sid, row[2])
            assert any(l.get("text") and "另一台电脑上用户文件夹" in l["text"] for l in locs), f"{key}: transcript missing"

        # Second sync: incremental fast path, no redundant writes / backups
        idx_before = len(list_backups(engine.base_dir))
        rep2 = engine.sync_all(reason="foreign-second", force_full=True, runtime=rt)
        assert not rep2["errors"], rep2["errors"]
        s2 = rep2["sessions"]
        assert s2["cache_hits"] >= 1, f"incremental cache not used: {s2}"
        assert s2["sessions_written"] == 0, f"unexpected writes on unchanged sync: {s2}"
        assert len(list_backups(engine.base_dir)) == idx_before, "incremental backup re-wrote unchanged content"
        print(f"  他人电脑/用户文件夹聊天（空 cwd + 外部正文目录 + 外来 uid）四端完整同步 ✓；"
              f"二次同步 cache_hits={s2['cache_hits']} 写入 0，增量跳过重复备份 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wbms_synthetic_"))
    old_localappdata = os.environ.get("LOCALAPPDATA")
    # Isolate %LOCALAPPDATA% so auth-file helpers never touch the real machine's auth directory
    os.environ["LOCALAPPDATA"] = str(tmp / "localappdata")
    (tmp / "localappdata").mkdir(parents=True, exist_ok=True)
    try:
        print("synthetic root:", tmp)
        test_model_mapping_unit()
        test_jsonl_merge_unit()
        profiles, meta = build_fixture(tmp)
        test_four_way_sync(tmp, profiles, meta)
        test_account_vault()
        test_ai_home_isolation()
        test_deletion_propagation_and_manual_mode()
        test_foreign_user_folder_and_incremental()
        print("\nALL SYNTHETIC TESTS PASSED")
    finally:
        if old_localappdata is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old_localappdata
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

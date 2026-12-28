"""Safe, turn-aware, chain-preserving JSONL transcript merger.

Designed from verified WorkBuddy source (LocalConversationJsonlPager,
groupByConversationRequest, collectRequestGroups, exportSession/installSession):
- Groups records by providerData.conversationRequestId (turns) so function_call and
  function_call_result of a turn are NEVER split across two interleaved branches.
- Deduplicates by record `id` (NOT by raw line string like naive merges do), choosing
  the most complete variant.
- Rebuilds a strictly forward `parentId` chain with zero dangling links.
- Rewrites planFilePath / codebuddy.ai/planFilePath directory prefixes (official behavior).
- Refuses to produce output that fails structural validation (caller keeps target intact).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .paths import sha256_bytes

CUSTOM_ITEM_TYPES = {
    "custom-title",
    "ai-title",
    "file-history-snapshot",
    "summary",
    "topic",
    "goal-result",
    "goal-progress",
    "resend-fork-notice",
    "session-meta",
}

CHAIN_TYPES = {"message", "reasoning", "function_call", "function_call_result"}


def is_chain_node(rec: dict) -> bool:
    """Main conversation chain nodes walked by walkBranch().

    Verified on healthy real transcripts: message/reasoning/function_call/
    function_call_result form one linear parentId chain (walkBranch(tip) reaches
    100% of them). Metadata records (session-meta, ai-title, file-history-snapshot)
    and side records (acp-terminal-state, context-usage with their own parentId)
    are NOT part of the main chain and must be left untouched.
    """
    return rec.get("type") in CHAIN_TYPES and bool(read_string(rec.get("id")))


def is_record(v: Any) -> bool:
    return isinstance(v, dict)


def read_string(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and v.strip() else None


def is_system_teammate_message(rec: dict) -> bool:
    pd = rec.get("providerData")
    if isinstance(pd, dict):
        tm = pd.get("teammateMessage")
        if isinstance(tm, dict) and isinstance(tm.get("from"), str):
            return True
    return False


def is_real_user_message(rec: dict) -> bool:
    if rec.get("type") != "message" or rec.get("role") != "user":
        return False
    pd = rec.get("providerData")
    pd = pd if isinstance(pd, dict) else {}
    if (
        pd.get("skipRun") is True
        or pd.get("isMeta") is True
        or pd.get("isCompactInternal") is True
        or isinstance(pd.get("compactType"), str)
        or is_system_teammate_message(rec)
    ):
        return False
    return True


def conversation_request_id(rec: dict) -> Optional[str]:
    pd = rec.get("providerData")
    pd = pd if isinstance(pd, dict) else {}

    def s(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    r = s(pd.get("conversationRequestId")) or s(pd.get("requestId")) or s(
        rec.get("conversationRequestId")
    ) or s(rec.get("requestId"))
    if not r:
        return None
    tid = s(pd.get("traceId")) or s(rec.get("traceId"))
    if tid is not None and r == tid:
        return None
    return r


def json_escape_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)[1:-1]


@dataclass
class ParsedLine:
    raw: str
    obj: Optional[dict]
    error: Optional[str] = None
    dropped_tail: bool = False


def parse_jsonl_text(text: str) -> tuple[list[dict], list[str], Optional[str]]:
    """Parse JSONL preserving raw lines. Returns (lines, raws, fatal_error).

    Only a trailing non-newline-terminated incomplete JSON line (torn tail of an
    in-progress append) may be ignored, and is reported. Any invalid interior line
    is fatal for merging (caller will not overwrite target).
    """
    if not text:
        return [], [], None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    ends_nl = normalized.endswith("\n")
    parts = normalized.split("\n")
    if ends_nl:
        parts = parts[:-1]
    objs: list[dict] = []
    raws: list[str] = []
    for i, raw in enumerate(parts):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception as e:
            is_last = i == len(parts) - 1
            if is_last and not ends_nl:
                # torn trailing write; skip only this incomplete last line
                continue
            return [], [], f"第 {i + 1} 行 JSON 解析失败（非末尾残缺行）: {e}"
        if not isinstance(obj, dict):
            return [], [], f"第 {i + 1} 行不是 JSON 对象"
        objs.append(obj)
        raws.append(stripped)
    return objs, raws, None


def _record_key(rec: dict, raw: str) -> str:
    rid = read_string(rec.get("id"))
    if rid:
        return "id:" + rid
    return "rawsha:" + sha256_bytes(raw.encode("utf-8"))[:24]


def _variant_score(rec: dict, raw: str) -> tuple:
    status = str(rec.get("status") or "")
    status_rank = 2 if status == "completed" else (1 if status in ("cancelled", "interrupted") else 0)
    not_compact = 0 if rec.get("_compactTruncated") else 1
    return (status_rank, not_compact, len(raw), int(rec.get("timestamp") or 0) if str(rec.get("timestamp") or "").isdigit() else 0)


def _ts(rec: dict, fallback: float) -> float:
    ts = rec.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        return float(ts)
    if isinstance(ts, str) and ts.strip().isdigit():
        return float(ts.strip())
    return fallback


def _rewrite_line_paths(
    raw: str,
    sid: str,
    src_plans_dir: Optional[str],
    dst_plans_dir: Optional[str],
) -> str:
    """Official transcriptCopier-style plan path rewrite (jsonEscaped substring replace)."""
    out = raw
    if src_plans_dir and dst_plans_dir and os.path.normpath(src_plans_dir) != os.path.normpath(dst_plans_dir):
        pairs = [
            (json_escape_str(src_plans_dir), json_escape_str(dst_plans_dir)),
            (
                json_escape_str(src_plans_dir.replace("\\", "/")),
                json_escape_str(dst_plans_dir.replace("\\", "/")),
            ),
        ]
        # Replace longest escaped forms first so backslash/slash variants never partially overlap
        for a, b in sorted(pairs, key=lambda x: -len(x[0])):
            out = out.replace(a, b)
    return out


@dataclass
class Block:
    key: tuple
    records: list[dict] = field(default_factory=list)
    raws: list[str] = field(default_factory=list)
    min_ts: float = 0.0
    first_order: int = 0
    has_real_user: bool = False


def _build_blocks(objs: list[dict], raws: list[str]) -> list[Block]:
    """Group records into turns ('req', conversationRequestId) or atomic meta/user blocks.

    Any record carrying a conversationRequestId belongs to that turn, guaranteeing
    all function_call / function_call_result records of a turn stay together.
    """
    blocks: dict[tuple, Block] = {}
    order_counter = 0
    for idx, (rec, raw) in enumerate(zip(objs, raws)):
        u = conversation_request_id(rec)
        if u:
            bkey = ("req", u)
        elif is_real_user_message(rec):
            bkey = ("uid", read_string(rec.get("id")) or f"pos-{idx}")
        else:
            bkey = ("meta", _record_key(rec, raw))
        blk = blocks.get(bkey)
        if blk is None:
            t = _ts(rec, float(idx))
            blk = Block(key=bkey, min_ts=t, first_order=order_counter, has_real_user=is_real_user_message(rec))
            order_counter += 1
            blocks[bkey] = blk
        else:
            blk.min_ts = min(blk.min_ts, _ts(rec, blk.min_ts))
        blk.records.append(rec)
        blk.raws.append(raw)
    out = sorted(blocks.values(), key=lambda b: (b.min_ts, b.first_order))
    return out


def _order_records_in_turn(recs: list[dict], raws: list[str]) -> tuple[list[dict], list[str]]:
    """Order a turn's merged records respecting parentId chain where possible."""
    n = len(recs)
    if n <= 1:
        return list(recs), list(raws)
    id_to_pos = {}
    for i, r in enumerate(recs):
        rid = read_string(r.get("id"))
        if rid and rid not in id_to_pos:
            id_to_pos[rid] = i

    # Topological relaxation using parentId edges inside the turn (max 3 passes, cycle-safe)
    order = list(range(n))
    pos_in_order = {idx: p for p, idx in enumerate(order)}
    for _ in range(min(n, 8)):
        moved = False
        for target_idx in range(n):
            r = recs[target_idx]
            pid = read_string(r.get("parentId"))
            if not pid or pid not in id_to_pos:
                continue
            parent_idx = id_to_pos[pid]
            cur_p = pos_in_order[target_idx]
            par_p = pos_in_order[parent_idx]
            if par_p > cur_p:
                # move target right after parent
                order.pop(cur_p)
                new_par_p = order.index(parent_idx)
                order.insert(new_par_p + 1, target_idx)
                pos_in_order = {idx: p for p, idx in enumerate(order)}
                moved = True
        if not moved:
            break
    return [recs[i] for i in order], [raws[i] for i in order]


def merge_transcripts(
    sources: list[tuple[str, Optional[str]]],
    sid: str,
    dst_plans_dir: Optional[str] = None,
) -> tuple[Optional[str], dict]:
    """Merge multiple transcript texts (each as (text, source_config_dir)) into one.

    Returns (merged_text, info). info['ok'] is False when sources contain invalid
    interior JSON or validation would produce a broken conversation; in that case
    merged_text is None and caller MUST keep target file unchanged.
    """
    info: dict = {"ok": False, "sid": sid, "warnings": [], "merged_turns": 0, "merged_records": 0}
    # Deduplicate identical sources first (same transcript copied to several instances)
    per_source = []
    seen_text_sha: set[str] = set()
    for text, src_cfg in sources:
        if text is None:
            continue
        tsha = sha256_bytes(text.encode("utf-8"))
        if tsha in seen_text_sha:
            continue
        seen_text_sha.add(tsha)
        objs, raws, err = parse_jsonl_text(text)
        if err:
            info["warnings"].append(f"来源存在不可安全合并的记录（已保护不覆盖）: {err}")
            return None, info
        per_source.append((objs, raws, src_cfg))

    if not per_source:
        return "", info

    # Rewrite plan path prefixes per source BEFORE keying/variant comparison so keys are comparable
    all_records: dict[str, tuple[dict, str]] = {}
    # Collect block key -> source index -> list of (record, raw)
    block_map: dict[tuple, dict[int, list[tuple[dict, str]]]] = {}
    src_texts: dict[int, str] = {}
    src_keys: dict[int, set[str]] = {}
    src_max_ts: dict[int, float] = {}

    for sidx, (objs, raws, src_cfg) in enumerate(per_source):
        src_plans = os.path.join(src_cfg, "plans", sid) if src_cfg else None
        local_objs = []
        local_raws = []
        for o, raw in zip(objs, raws):
            new_raw = _rewrite_line_paths(raw, sid, src_plans, dst_plans_dir)
            if new_raw != raw:
                try:
                    new_obj = json.loads(new_raw)
                    if not isinstance(new_obj, dict):
                        new_obj = o
                        new_raw = raw
                except Exception:
                    new_obj = o
                    new_raw = raw
            else:
                new_obj = o
            local_objs.append(new_obj)
            local_raws.append(new_raw)
        # Dedup within source by record key (prefer most complete variant)
        seen_local: dict[str, int] = {}
        dedup_objs: list[dict] = []
        dedup_raws: list[str] = []
        for o, r in zip(local_objs, local_raws):
            k = _record_key(o, r)
            if k in seen_local:
                prev_i = seen_local[k]
                if _variant_score(o, r) > _variant_score(dedup_objs[prev_i], dedup_raws[prev_i]):
                    dedup_objs[prev_i] = o
                    dedup_raws[prev_i] = r
            else:
                seen_local[k] = len(dedup_objs)
                dedup_objs.append(o)
                dedup_raws.append(r)
        src_keys[sidx] = set(seen_local.keys())
        src_max_ts[sidx] = max((_ts(o, 0.0) for o in dedup_objs), default=0.0)
        src_texts[sidx] = ("\n".join(dedup_raws) + "\n") if dedup_raws else ""
        # Attach records to blocks
        src_blocks = _build_blocks(dedup_objs, dedup_raws)
        for blk in src_blocks:
            entry = block_map.setdefault(blk.key, {})
            entry[sidx] = list(zip(blk.records, blk.raws))

    # Merge blocks across sources
    merged_blocks: list[Block] = []
    for bkey, per_src in block_map.items():
        # Backbone source: most records, tie-break by earlier source order (deterministic)
        backbone_s = sorted(per_src.keys(), key=lambda s: (-len(per_src[s]), s))[0]
        backbone = per_src[backbone_s]
        out_objs = [o for o, _ in backbone]
        out_raws = [r for _, r in backbone]
        key_to_i: dict[str, int] = {}
        for i, (o, r) in enumerate(backbone):
            key_to_i.setdefault(_record_key(o, r), i)

        # Merge records from other sources with same id: pick better variant in-place
        for sidx in sorted(per_src.keys()):
            if sidx == backbone_s:
                continue
            for o, r in per_src[sidx]:
                k = _record_key(o, r)
                i = key_to_i.get(k)
                if i is not None:
                    if _variant_score(o, r) > _variant_score(out_objs[i], out_raws[i]):
                        out_objs[i] = o
                        out_raws[i] = r
                else:
                    # Insert after its parentId if parent is already in this block
                    insert_at = len(out_objs)
                    pid = read_string(o.get("parentId"))
                    if pid:
                        for j in range(len(out_objs) - 1, -1, -1):
                            if read_string(out_objs[j].get("id")) == pid:
                                insert_at = j + 1
                                break
                    out_objs.insert(insert_at, o)
                    out_raws.insert(insert_at, r)
                    key_to_i = {_record_key(oo, rr): ii for ii, (oo, rr) in enumerate(zip(out_objs, out_raws))}

        out_objs, out_raws = _order_records_in_turn(out_objs, out_raws)
        ts_candidates = [_ts(o, 0.0) for o in out_objs]
        min_ts = min((t for t in ts_candidates if t > 0), default=0.0)
        # earliest occurrence order for deterministic tie-breaking
        first_order = min(min(i for i, o in enumerate(per_src[s]) if True) * 0 + s for s in per_src.keys())
        has_user = any(is_real_user_message(o) for o in out_objs)
        merged_blocks.append(
            Block(
                key=bkey,
                records=out_objs,
                raws=out_raws,
                min_ts=min_ts,
                first_order=first_order,
                has_real_user=has_user,
            )
        )

    # Sort blocks chronologically by their earliest timestamp; fallback to turn key stability
    # For deterministic ordering, use (min_ts, first_order_in_file_in_backbone)
    def block_sort_key(b: Block):
        # compute backbone min index position from raws is unnecessary; use min_ts + stable bkey repr
        return (b.min_ts, repr(b.key))

    merged_blocks.sort(key=block_sort_key)

    flat_objs: list[dict] = []
    flat_raws: list[str] = []
    for b in merged_blocks:
        flat_objs.extend(b.records)
        flat_raws.extend(b.raws)

    # Dedup global by record key (cross-block id collisions if any: keep first, merge position early)
    seen_global: set[str] = set()
    g_objs: list[dict] = []
    g_raws: list[str] = []
    for o, r in zip(flat_objs, flat_raws):
        k = _record_key(o, r)
        if k in seen_global:
            info["warnings"].append(f"跨轮次发现重复记录 id，已安全去重: {k[:40]}")
            continue
        seen_global.add(k)
        g_objs.append(o)
        g_raws.append(r)

    # Global single-chain rebuild: graft every chain node onto the previous chain node
    # so walkBranch(tip) reaches 100% of history (including both sides of a merged fork).
    last_chain_id: Optional[str] = None
    repaired_parent = 0
    final_lines: list[str] = []
    for i, o in enumerate(g_objs):
        orig_raw = g_raws[i].strip()
        rid = read_string(o.get("id"))
        chain_node = is_chain_node(o)
        changed = False
        raw_out = orig_raw
        if chain_node:
            o2 = dict(o)
            is_compact_node = (
                "logicalParentId" in o2
                and o2.get("logicalParentId") is not None
                and o2.get("parentId") is None
                and "parentId" not in o2
            )
            if is_compact_node:
                # Preserve compaction semantics (hasCompactedHistory detection relies on this shape)
                pass
            elif last_chain_id is None:
                if "parentId" in o2:
                    o2.pop("parentId", None)
                    changed = True
            elif o2.get("parentId") != last_chain_id:
                o2["parentId"] = last_chain_id
                changed = True
            if changed:
                repaired_parent += 1
                raw_out = json.dumps(o2, ensure_ascii=False)
            last_chain_id = rid
        # Strip any stray newlines (safety)
        raw_out = raw_out.replace("\r", "").replace("\n", "")
        final_lines.append(raw_out)

    merged_text = ("\n".join(final_lines) + "\n") if final_lines else ""
    ok, v_err = validate_transcript_text(merged_text)
    info["warnings"].extend(
        [f"修复父链链接 {repaired_parent} 处"] if repaired_parent else []
    )
    info["merged_turns"] = len(merged_blocks)
    info["merged_records"] = len(final_lines)
    if ok:
        # Merging diverged branches must never invent new dangling tool calls. Real single
        # transcripts legitimately contain interrupted (unpaired) calls, so compare against
        # the sources instead of rejecting any unpaired call outright.
        src_unpaired = sum(_count_unpaired(objs) for objs, _r, _c in per_source)
        merged_unpaired = _count_unpaired([json.loads(l) for l in final_lines])
        if merged_unpaired > src_unpaired:
            ok = False
            v_err = f"合并后出现 {merged_unpaired - src_unpaired} 个多余的工具调用（分叉拼接错位）"
    info["ok"] = ok
    if not ok:
        fb = _pick_single_branch(per_source, src_texts, src_keys, src_max_ts)
        if fb is not None:
            fb_idx, fb_text, fb_reason = fb
            ok_fb, _err_fb = validate_transcript_text(fb_text)
            if ok_fb:
                info["ok"] = True
                info["fallback"] = True
                info["fallback_source"] = fb_idx
                info["merged_records"] = fb_text.count("\n")
                info["warnings"].append(
                    f"多端内容已分叉，合并会错位（{v_err}）；已自动采用{fb_reason}的那一路完整分支，保证最新对话不丢"
                )
                return fb_text, info
        info["warnings"].append(f"合并结果未通过完整性校验，拒绝写入: {v_err}")
        return None, info
    return merged_text, info


def _count_unpaired(objs: list[dict]) -> int:
    calls: dict[str, int] = {}
    results: set[str] = set()
    for o in objs:
        if not isinstance(o, dict):
            continue
        t = o.get("type")
        if t == "function_call":
            cid = o.get("callId") or o.get("id")
            if isinstance(cid, str) and cid:
                calls[cid] = calls.get(cid, 0) + 1
        elif t == "function_call_result":
            cid = o.get("callId") or o.get("id")
            if isinstance(cid, str) and cid:
                results.add(cid)
    return sum(1 for cid, n in calls.items() if cid not in results)


def _pick_single_branch(
    per_source,
    src_texts: dict[int, str],
    src_keys: dict[int, set[str]],
    src_max_ts: dict[int, float],
) -> Optional[tuple[int, str, str]]:
    """Choose one complete branch when branches cannot be merged losslessly.

    Preference:
      1. a source whose record-id set is a superset of every other source (lossless);
      2. otherwise the source with the newest record timestamp (ties: most records).
    """
    idxs = [i for i in src_texts if src_texts.get(i)]
    if not idxs:
        return None
    all_keys: set[str] = set()
    for i in idxs:
        all_keys |= src_keys.get(i, set())
    supersets = [i for i in idxs if src_keys.get(i, set()) >= all_keys]
    if supersets:
        best = max(supersets, key=lambda i: (len(src_keys.get(i, set())), src_max_ts.get(i, 0.0), -i))
        return best, src_texts[best], "内容最完整"
    best = max(idxs, key=lambda i: (src_max_ts.get(i, 0.0), len(src_keys.get(i, set())), -i))
    return best, src_texts[best], "最新"


def validate_transcript_text(text: str) -> tuple[bool, Optional[str]]:
    """Strict structural validation for a conversation JSONL."""
    if not text:
        return True, None
    parts = text.split("\n")
    if parts[-1] != "":
        return False, "文件未以换行符结尾"
    lines = [p for p in parts[:-1] if p.strip()]
    objs: list[dict] = []
    for i, ln in enumerate(lines):
        try:
            o = json.loads(ln)
        except Exception as e:
            return False, f"第 {i + 1} 行非法 JSON: {e}"
        if not isinstance(o, dict):
            return False, f"第 {i + 1} 行不是对象"
        objs.append(o)
    ids: set[str] = set()
    fc_callids: set[str] = set()
    fr_callids: list[tuple[int, str]] = []
    fc_positions: list[tuple[int, str]] = []
    last_fr_pos = -1
    last_real_user_pos = -1

    for i, o in enumerate(objs):
        rid = o.get("id")
        if isinstance(rid, str) and rid:
            if rid in ids:
                return False, f"第 {i + 1} 行出现重复记录 id: {rid}"
            ids.add(rid)
        t = o.get("type")
        if t == "function_call":
            cid = o.get("callId")
            if not isinstance(cid, str) or not cid:
                # some custom tools may omit callId; fall back to id for pairing identity
                cid = rid if isinstance(rid, str) else None
            if cid:
                if cid in fc_callids:
                    return False, f"重复的工具调用 callId: {cid}（会导致 11149 工具记录重复）"
                fc_callids.add(cid)
                fc_positions.append((i, cid))
        elif t == "function_call_result":
            cid = o.get("callId") or o.get("id")
            if isinstance(cid, str) and cid:
                fr_callids.append((i, cid))
                if i > last_fr_pos:
                    last_fr_pos = i

    fr_cids = {cid for _, cid in fr_callids}
    for pos, cid in fr_callids:
        if cid not in fc_callids:
            return False, f"工具结果缺少对应调用 callId: {cid}（会导致 11148 工具记录不完整）"

    # NOTE: an unpaired function_call (no result) is tolerated: real WorkBuddy transcripts
    # contain interrupted/cancelled tool calls in the middle of a conversation (verified on
    # healthy live data). Only merge-time accounting detects calls invented by bad splicing.

    # Verify parentId acyclic & forward
    pos_of_id: dict[str, int] = {}
    chain_nodes: list[dict] = []
    has_compact_node = False
    for i, o in enumerate(objs):
        rid = o.get("id")
        if isinstance(rid, str) and rid and rid not in pos_of_id:
            pos_of_id[rid] = i
        if is_chain_node(o):
            chain_nodes.append(o)
            if o.get("logicalParentId") is not None and o.get("parentId") is None:
                has_compact_node = True
    for i, o in enumerate(objs):
        pid = o.get("parentId")
        if pid is not None and pid != "":
            if not isinstance(pid, str) or pid not in pos_of_id:
                return False, f"第 {i + 1} 行 parentId 悬空: {pid}"
            if pos_of_id[pid] >= i:
                return False, f"第 {i + 1} 行 parentId 非前向链接（链断裂/成环）"

    # Single-chain reachability: walking back from the last chain node must visit every
    # non-compaction chain node (matches healthy real transcripts: 100% reachable).
    if chain_nodes and not has_compact_node:
        by_id = {o["id"]: o for o in chain_nodes if isinstance(o.get("id"), str)}
        tip = chain_nodes[-1]["id"]
        visited = set()
        cur = tip
        while isinstance(cur, str) and cur and cur not in visited and cur in by_id:
            visited.add(cur)
            nxt = by_id[cur].get("parentId")
            cur = nxt if isinstance(nxt, str) else None
        all_ids = {o["id"] for o in chain_nodes if isinstance(o.get("id"), str)}
        unreachable = all_ids - visited
        if unreachable:
            return False, f"存在 {len(unreachable)} 个链节点无法从末尾 tip 沿 parentId 回溯到达（分叉/断链会导致模型失忆）"
    return True, None

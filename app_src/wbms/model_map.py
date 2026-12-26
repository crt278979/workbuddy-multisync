"""Cross-account model mapping so a session continued on another account picks a valid model.

Verified from real caches: CN and AI catalogs share only 12 model IDs of 57/42;
e.g. `hy4flash-free` exists on both (CN default), `kimi-k3.2-flash` exists on AI
but NOT on CN. Continuing on another account with an unavailable model ID triggers
'无该模型权限' (11136) or context-window mismatch. This module maps models cleanly:
  1. same ID available on target -> keep (zero loss, same model)
  2. alias / relatedModels match -> map to target model
  3. same family (kimi/glm/gpt/deepseek/hy/minimax/qwen/claude/gemini/grok/hunyuan)
     -> map to closest target family model
  4. fallback to target default model (isDefault / auto / default) or None (account default)
Also returns target model's default context window so context_window column matches.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import re
from typing import Optional

from .profiles import InstanceProfile

_CATALOG_CACHE: dict[str, tuple[float, dict[str, dict]]] = {}

FAMILY_PATTERNS = [
    ("kimi", re.compile(r"^kimi", re.I)),
    ("glm", re.compile(r"^glm", re.I)),
    ("gpt", re.compile(r"^gpt", re.I)),
    ("deepseek", re.compile(r"^deepseek", re.I)),
    ("hunyuan", re.compile(r"^(hy\d|hunyuan)", re.I)),
    ("minimax", re.compile(r"^minimax", re.I)),
    ("qwen", re.compile(r"^qwen", re.I)),
    ("claude", re.compile(r"^claude", re.I)),
    ("gemini", re.compile(r"^gemini", re.I)),
    ("grok", re.compile(r"^grok", re.I)),
    ("doubao", re.compile(r"^doubao", re.I)),
]


def _models_from_product_config(obj) -> Optional[list]:
    if not isinstance(obj, dict):
        return None
    snap = obj.get("product-config-snapshot")
    if isinstance(snap, dict):
        data = snap.get("data")
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return data["models"]
    if isinstance(obj.get("models"), list):
        return obj["models"]
    return None


def load_model_catalog(p: InstanceProfile) -> dict[str, dict]:
    """Return {model_id: model_dict} from profile's cached product config."""
    cfg = p.config_dir
    storage = os.path.join(cfg, "storage")
    candidates = []
    if os.path.isdir(storage):
        for root, dirs, files in os.walk(storage):
            if "wb-product-config.json" in files:
                fp = os.path.join(root, "wb-product-config.json")
                # Main-app scope dir contains conversation-list.json / home.json / preferences.json
                is_main_scope = any(
                    m in files for m in ("conversation-list.json", "home.json", "preferences.json", "input-menu-snapshot.json")
                )
                try:
                    candidates.append((1 if is_main_scope else 0, os.path.getmtime(fp), fp))
                except OSError:
                    pass
    latest_mtime = max((c[1] for c in candidates), default=0.0)
    cached = _CATALOG_CACHE.get(cfg)
    if cached and cached[0] == latest_mtime:
        return cached[1]

    best_models: Optional[list] = None
    best_rank = -1
    # Prefer main-app scope snapshot; within same tier pick larger models list (most complete)
    for is_main, _, fp in sorted(candidates, reverse=True):
        try:
            obj = json.loads(open(fp, "r", encoding="utf-8").read() or "{}")
            ms = _models_from_product_config(obj)
            if ms and len(ms) > 0:
                rank = (10 if is_main else 0) + len(ms) / 1000.0
                if best_models is None or rank > best_rank:
                    best_models = ms
                    best_rank = rank
        except Exception:
            continue
    if not best_models:
        # Fallback: gzip base64 blob in local_storage
        ls = os.path.join(cfg, "local_storage")
        if os.path.isdir(ls):
            for fn in os.listdir(ls):
                if not fn.endswith(".info"):
                    continue
                try:
                    raw = open(os.path.join(ls, fn), "r", encoding="utf-8", errors="ignore").read()
                    if raw.startswith('"H4sIA'):
                        dec = gzip.decompress(base64.b64decode(json.loads(raw))).decode("utf-8")
                        ms = _models_from_product_config(json.loads(dec))
                        if ms and (best_models is None or len(ms) > len(best_models)):
                            best_models = ms
                except Exception:
                    continue

    catalog: dict[str, dict] = {}
    for m in best_models or []:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip():
            catalog[m["id"]] = m
    _CATALOG_CACHE[cfg] = (latest_mtime, catalog)
    return catalog


def context_window_default(model: Optional[dict]) -> Optional[int]:
    if not isinstance(model, dict):
        return None
    cw = model.get("contextWindow")
    if isinstance(cw, dict):
        dl = cw.get("defaultLength")
        if isinstance(dl, (int, float)) and dl > 0:
            return int(dl)
    if isinstance(cw, (int, float)) and cw > 0:
        return int(cw)
    for k in ("maxInputTokens", "maxAllowedSize"):
        v = model.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return None


def _family_of(model_id: str) -> Optional[str]:
    for fam, rx in FAMILY_PATTERNS:
        if rx.search(model_id):
            return fam
    return None


def _version_tokens(model_id: str) -> list[str]:
    return re.findall(r"\d+(?:\.\d+)?", model_id)


def resolve_model_for_target(
    src_model: Optional[str],
    target_catalog: dict[str, dict],
) -> tuple[Optional[str], Optional[int], str]:
    """Return (target_model_id, target_context_window_default, note)."""
    src = (src_model or "").strip()
    if not src:
        return None, None, "会话未记录模型，使用目标账号默认模型"
    if not target_catalog:
        return src, None, "未读取到目标账号模型目录，保持原模型不变"

    # 1. Exact same model ID available on target account
    if src in target_catalog:
        cw = context_window_default(target_catalog[src])
        return src, cw, f"模型 {src} 在目标账号可用，保持原模型不变（无损衔接）"

    # 2. Alias / relatedModels match
    for mid, m in target_catalog.items():
        aliases = m.get("aliases")
        if isinstance(aliases, list) and src in aliases:
            return mid, context_window_default(m), f"模型 {src} 按别名映射到目标可用模型 {mid}"
        rel = m.get("relatedModels")
        if isinstance(rel, dict):
            vals = [v for v in rel.values() if isinstance(v, str)]
            if src in vals:
                return mid, context_window_default(m), f"模型 {src} 按关联模型映射到目标可用模型 {mid}"
        elif isinstance(rel, list) and src in rel:
            return mid, context_window_default(m), f"模型 {src} 按关联模型映射到目标可用模型 {mid}"

    # 3. Same-family match (avoid image/video/completion-only models)
    fam = _family_of(src)
    if fam:
        src_versions = _version_tokens(src)
        fam_candidates = []
        for mid, m in target_catalog.items():
            if _family_of(mid) != fam:
                continue
            low = mid.lower()
            if any(x in low for x in ("image", "video", "completion", "codewise", "rewrite", "jump", "nes-")):
                continue
            score = 0
            # prefer matching major version prefix e.g. kimi-k3 vs kimi-k3.2
            mid_versions = _version_tokens(mid)
            if src_versions and mid_versions:
                if src_versions[0].split(".")[0] == mid_versions[0].split(".")[0]:
                    score += 5
                # shared textual stem after family
                src_stem = src.lower()
                mid_stem = low
                for tok in ("flash", "pro", "turbo", "free", "std", "preview", "mini", "max"):
                    if tok in src_stem and tok in mid_stem:
                        score += 2
            if m.get("isDefault"):
                score += 1
            fam_candidates.append((score, mid, m))
        if fam_candidates:
            fam_candidates.sort(key=lambda x: (-x[0], len(x[1])))
            _, mid, m = fam_candidates[0]
            return mid, context_window_default(m), f"模型 {src} 目标账号无同 ID，已映射到同族可用模型 {mid}"

    # 4. Fallback to target default model
    default_id = None
    for mid, m in target_catalog.items():
        if m.get("isDefault") is True:
            default_id = mid
            break
    if not default_id:
        for cand in ("auto", "default", "default-model", "balanced-model", "hy4flash-free"):
            if cand in target_catalog:
                default_id = cand
                break
    if default_id:
        return (
            default_id,
            context_window_default(target_catalog[default_id]),
            f"模型 {src} 在目标账号不可用，已回退到目标默认模型 {default_id}",
        )
    return None, None, f"模型 {src} 在目标账号不可用且无默认模型，交给客户端自动选择"


def remap_session_model_fields(
    row: dict,
    target_profile: InstanceProfile,
    source_brand: str,
    report: dict,
    catalog: Optional[dict] = None,
) -> None:
    """Mutate built target row's model/context_window when needed for cross-brand continuation.

    `catalog` may be supplied by the caller (e.g. a clone without its own product-config
    snapshot reuses its same-brand original's catalog).
    """
    if catalog is None:
        catalog = load_model_catalog(target_profile)
    src_model = row.get("model")
    if source_brand == target_profile.brand:
        # Same brand uses identical catalog; keep untouched
        return
    mapped, cw, note = resolve_model_for_target(src_model, catalog)
    if mapped and mapped != src_model:
        row["model"] = mapped
        if cw:
            row["context_window"] = cw
        else:
            row["context_window"] = None
        key = f"{src_model} -> {mapped}"
        mappings = report.setdefault("model_mappings", {})
        if key not in mappings:
            mappings[key] = {"target": target_profile.label, "note": note}
    elif mapped == src_model:
        # Same model ID exists on target: align context_window to target model default if current is missing
        if cw and not row.get("context_window"):
            row["context_window"] = cw
    else:
        row["model"] = None
        row["context_window"] = None

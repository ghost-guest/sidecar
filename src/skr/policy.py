"""Policy: turn retrieved candidates into an inject / hint / drop decision.

Also owns the session state machine:
    suggested -> loaded -> active -> (dormant)
and keeps a mounted capability from being re-injected every turn.
"""
from __future__ import annotations

import time

from . import textutil


def _bias(cfg: dict, client: str) -> float:
    clients = cfg.get("clients") or {}
    c = clients.get(client) or {}
    try:
        return float(c.get("tier_bias", 0.0) or 0.0)
    except Exception:
        return 0.0


def _load_line(c: dict) -> str:
    name = c["name"]
    ls = c.get("load_spec") or {}
    if ls.get("type") == "mcp":
        return f"`{name}` (MCP tool: {ls.get('server')} › {ls.get('tool')})"
    path = ls.get("path")
    if path:
        return f"`{name}` — 加载: Read `{path}`"
    return f"`{name}`"


def _inject_block(items: list[dict]) -> str:
    lines = ["[skr] 这轮可能用得上以下技能（按需读取，用不上就忽略）："]
    for c in items:
        lines.append(f"- {_load_line(c)}")
    return "\n".join(lines)


def _hint_block(items: list[dict]) -> str:
    names = ", ".join(c["name"] for c in items)
    return f"[skr] 还可能用到: {names}（需要时调 `skr load <id>`）"


def decide(
    candidates: list[dict],
    state: dict,
    cfg: dict,
    prompt: str,
    client: str = "cli",
) -> dict:
    rcfg = cfg.get("route") or {}
    inject_thr = float(rcfg.get("inject_threshold", 0.72)) + _bias(cfg, client)
    hint_thr = float(rcfg.get("hint_threshold", 0.55)) + _bias(cfg, client)
    max_inject = int(rcfg.get("max_inject_skills", 2))
    max_tokens = int(rcfg.get("max_inject_tokens", 400))
    drift_thr = float(rcfg.get("drift_threshold", 0.35))
    remind_every = int(rcfg.get("sticky_reminder_every", 10))

    turn = int(state.get("turn", 0)) + 1
    active: dict = dict(state.get("active") or {})

    inject: list[dict] = []
    hint: list[dict] = []
    sticky: list[dict] = []
    dropped: list[dict] = []

    now = time.time()
    by_id = {c["id"]: c for c in candidates}

    # Age the active set. A mounted skill stays mounted while retrieval keeps
    # finding it (it is simply not injected again). Only after it has been
    # absent from the candidate list for several consecutive turns do we let
    # it go dormant, so a later re-match can inject it again.
    # (Short follow-ups like "再加一页" have no lexical overlap with the first
    # message; never treat one low-similarity turn as a topic change.)
    for cid in list(active.keys()):
        info = active[cid]
        info["turns"] = int(info.get("turns", 0)) + 1
        if cid in by_id:
            info["miss"] = 0
        else:
            info["miss"] = int(info.get("miss", 0)) + 1
            if info["miss"] >= 3 or info["turns"] > 60:
                active.pop(cid, None)
        anchor = info.get("anchor", "")
        if anchor:
            info["last_sim"] = round(textutil.lexical_similarity(prompt, anchor), 3)

    # When something is already mounted, be stingier about injecting *another*
    # skill: raise the bar a little so we hint instead of piling on. Already
    # mounted skills are handled by the sticky branch and cost nothing.
    inject_bar = inject_thr + (0.06 if active else 0.0)

    for c in candidates:
        cid = c["id"]
        score = float(c.get("score", 0.0))
        if cid in active:
            sticky.append(c)
            continue
        if score >= inject_bar:
            inject.append(c)
        elif score >= hint_thr:
            hint.append(c)
        else:
            dropped.append(c)

    # budget: max_inject skills and max tokens -> overflow degrades to hint
    inject.sort(key=lambda c: c["score"], reverse=True)
    kept: list[dict] = []
    used_tokens = 0
    for c in inject:
        est = textutil.approx_tokens(_load_line(c)) + 12
        if len(kept) < max_inject and used_tokens + est <= max_tokens:
            kept.append(c)
            used_tokens += est
        else:
            hint.append(c)
    inject = kept
    hint.sort(key=lambda c: c["score"], reverse=True)
    hint = hint[:4]

    blocks: list[str] = []
    if inject:
        blocks.append(_inject_block(inject))
    if hint:
        blocks.append(_hint_block(hint))

    # every N turns, remind the model what is still mounted (≤30 tokens)
    if remind_every and turn % remind_every == 0 and active:
        names = ", ".join(
            by_id[cid]["name"] if cid in by_id else cid for cid in list(active)[:8]
        )
        blocks.append(f"[skr] 当前已挂载技能: {names}")

    # mount newly injected ones
    for c in inject:
        active[c["id"]] = {
            "at": now,
            "anchor": prompt[:500],
            "turns": 0,
            "injected_turn": turn,
            "score": c["score"],
        }

    return {
        "turn": turn,
        "inject": inject,
        "hint": hint,
        "sticky": sticky,
        "drop": dropped,
        "context": "\n".join(blocks).strip(),
        "active": active,
    }

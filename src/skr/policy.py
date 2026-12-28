"""[INPUT]: 依赖候选分数、角色、会话状态和配置阈值。
[OUTPUT]: 提供 inject、hint、sticky、角色注入限制及待加载状态。
[POS]: 决策层，供 Router 和离线评测共用。
[PROTOCOL]: Update this header on change, then check AGENTS.md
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


def _mcp_purpose(c: dict) -> str:
    """One-line purpose for an MCP tool, taken from its card summary."""
    text = " ".join(str(c.get("summary") or "").split())
    return text[:60].rstrip()


def _load_line(c: dict) -> str:
    name = c["name"]
    ls = c.get("load_spec") or {}
    if ls.get("type") == "mcp":
        server = ls.get("server") or ""
        tool = ls.get("tool") or name
        purpose = _mcp_purpose(c)
        tail = f"（{purpose}）" if purpose else ""
        return f"`{name}` — MCP：{server} 的 {tool}{tail}"
    path = ls.get("path")
    if path:
        return f"`{name}` — 必须先 Read `{path}`"
    return f"`{name}`"


def _inject_block(items: list[dict]) -> str:
    has_skill = any(
        (c.get("load_spec") or {}).get("type") != "mcp" and (c.get("load_spec") or {}).get("path")
        for c in items
    )
    header = (
        "[skr] 本轮命中以下高置信技能；开始实现前必须先用 Read 读取下列每个技能文件，未读取不得动手，确不匹配时先说明原因："
        if has_skill
        else "[skr] 本轮命中以下高置信能力："
    )
    lines = [header]
    # MCP tools from one big server collapse into a single line: the server
    # name plus at most three tool names (a server like jshook has 170+ tools).
    by_server: dict[str, list[dict]] = {}
    for c in items:
        ls = c.get("load_spec") or {}
        if ls.get("type") == "mcp":
            by_server.setdefault(str(ls.get("server") or "mcp"), []).append(c)
        else:
            lines.append(f"- {_load_line(c)}")
    for server, caps in by_server.items():
        if len(caps) == 1:
            lines.append(f"- {_load_line(caps[0])}")
            continue
        tools = "、".join(
            f"`{str(c['name']).split(':')[-1]}`" for c in caps[:3]
        )
        more = f" 等 {len(caps)} 个" if len(caps) > 3 else ""
        lines.append(f"- MCP：{server} 的 {tools}{more}（需要时调 `skr load <id>`）")
    return "\n".join(lines)


def _hint_block(items: list[dict]) -> str:
    names = ", ".join(c["name"] for c in items)
    return f"[skr] 还可能用到: {names}（需要时调 `skr load <id>`）"


def _role(c: dict) -> str:
    role = c.get("role")
    if not role:
        role = (c.get("signals") or {}).get("role")
    return str(role or "direct").strip().lower()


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
    remind_every = int(rcfg.get("sticky_reminder_every", 10))

    turn = int(state.get("turn", 0)) + 1
    active: dict = dict(state.get("active") or {})
    pending: dict = dict(state.get("pending") or {})

    inject: list[dict] = []
    hint: list[dict] = []
    sticky: list[dict] = []
    dropped: list[dict] = []

    now = time.time()
    by_id = {c["id"]: c for c in candidates}

    # 任务锚点由 Router 合并检索，连续低于提示阈值的技能退出 active。
    for cid in list(active.keys()):
        info = active[cid]
        info["turns"] = int(info.get("turns", 0)) + 1
        if float(by_id.get(cid, {}).get("score", 0.0)) >= hint_thr:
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
        if cid in active and score >= hint_thr and int(active[cid].get("used", 0)) > 0:
            sticky.append(c)
            continue
        role = _role(c)
        injectable = c.get("injectable", True) is not False and role not in {
            "always-on",
            "dispatcher",
        }
        if not injectable:
            if score >= hint_thr:
                hint.append(c)
            else:
                dropped.append(c)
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
    if remind_every and turn % remind_every == 0 and sticky:
        names = ", ".join(c["name"] for c in sticky[:8])
        blocks.append(f"[skr] 当前已挂载技能: {names}")

    # 注入只是建议，Read/显式 load 后才进入 active。
    pending = {cid: info for cid, info in pending.items()
               if turn - int(info.get("injected_turn", 0)) <= 2}
    for c in inject:
        pending[c["id"]] = {
            "at": now,
            "anchor": " ".join(textutil.query_tokens(prompt)[:96]),
            "prompt_hash": textutil.sha1(prompt),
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
        "pending": pending,
    }

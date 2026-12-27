"""[INPUT]: 依赖 SQLite FTS5、textutil 分词及可选向量后端。
[OUTPUT]: 提供候选检索、适用范围证据、入口概念加权及启发式评分。
[POS]: 检索层按范围块与正文块聚合，供 Router 和评测调用。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import collections
import json
import math
import re
import sqlite3
from typing import Any

from . import scope as scopeutil, textutil


def bm25_search(conn: sqlite3.Connection, prompt: str, limit: int = 40) -> list[tuple[str, float]]:
    """FTS5 BM25 search.

    Note: SQLite requires bm25() to run against the fts table alone (no JOIN /
    GROUP BY), so we filter and aggregate in Python afterwards.
    """
    terms = textutil.query_tokens(prompt)[:64]
    terms.extend("cx_" + item for item in sorted(scopeutil.concepts(prompt)))
    q = " OR ".join('"' + term + '"' for term in terms)
    if not q:
        return []
    try:
        rows = conn.execute(
            "SELECT cap_id, ord, bm25(fts_chunk) AS s FROM fts_chunk "
            "WHERE fts_chunk MATCH ? ORDER BY s LIMIT 2400",
            (q,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    allowed = {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM capability WHERE enabled=1 AND model_invocable=1"
        )
    }
    # 同一 Skill 的重复/长正文不累加，入口块与正文分别取最高分。
    scope_best: dict[str, float] = {}
    body_best: dict[str, float] = {}
    for r in rows:
        cid = r["cap_id"]
        if cid not in allowed:
            continue
        score = -float(r["s"])
        best = scope_best if int(r["ord"]) == 0 else body_best
        best[cid] = max(best.get(cid, 0.0), score)

    scores = {cid: 0.7 * scope_best.get(cid, 0.0) + 0.3 * body_best.get(cid, 0.0)
              for cid in scope_best.keys() | body_best.keys()}
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return ranked


def vector_search(
    conn: sqlite3.Connection, embedder, prompt: str, limit: int = 40
) -> list[tuple[str, float]]:
    """Brute-force cosine over stored int8/float32 vectors (tiny corpus)."""
    if embedder is None:
        return []
    rows = conn.execute(
        "SELECT v.cap_id AS cap_id, v.vec AS vec FROM vector v "
        "JOIN capability c ON c.id = v.cap_id "
        "WHERE c.enabled=1 AND c.model_invocable=1"
    ).fetchall()
    if not rows:
        return []
    np = embedder.np
    best: dict[str, float] = {}
    q = embedder.embed([prompt], kind="query")[0]
    for r in rows:
        vec = embedder.unpack(r["vec"])
        if vec.shape[0] != q.shape[0]:
            continue
        sim = float(np.dot(vec, q))
        cid = r["cap_id"]
        if sim > best.get(cid, -2.0):
            best[cid] = sim
    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [(cid, sim) for cid, sim in ranked]


def rrf_fuse(lists: list[list[tuple[str, float]]], k: int = 60) -> dict[str, float]:
    fused: dict[str, float] = {}
    for lst in lists:
        for rank, (cid, _score) in enumerate(lst, start=1):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
    return fused


def _bm25_conf(score: float, cal: float) -> float:
    if score <= 0:
        return 0.0
    return min(0.99, 1.0 - math.exp(-score / max(0.1, cal)))


def _vec_conf(cos: float) -> float:
    # multilingual-e5 cosines are compressed on this corpus: everything sits in
    # 0.83-0.87. Measured on 582 local skills: floor 0.83, span 0.05.
    # Vector-only hits can reach the "hint" band; "inject" needs BM25 agreement.
    return max(0.0, min(1.0, (cos - 0.83) / 0.05))


def search(
    conn: sqlite3.Connection,
    prompt: str,
    cfg: dict,
    embedder=None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """返回带范围证据的 0..1 启发式分数，分数未经概率校准。"""
    cal = float((cfg.get("route") or {}).get("bm25_calibration", 10.0))
    # BM25 magnitudes scale with log(corpus size); normalise so the same
    # thresholds work on a 10-skill toy corpus and on a 1000-skill one.
    try:
        n_docs = conn.execute(
            "SELECT COUNT(*) c FROM capability WHERE enabled=1"
        ).fetchone()["c"]
    except Exception:
        n_docs = 328
    cal = max(0.5, cal * math.log(max(2, n_docs) + 1) / math.log(329))
    bm25 = bm25_search(conn, prompt, limit=240)
    vec = vector_search(conn, embedder, prompt, limit=40) if embedder is not None else []

    fused = rrf_fuse([bm25, vec]) if (bm25 or vec) else {}
    if not fused:
        return []

    bm25_map = dict(bm25)
    vec_map = dict(vec)
    # prior (EMA feedback) boosts/suppresses a capability by up to ±15%
    prior = {
        r["cap_id"]: float(r["ema"] or 0.0)
        for r in conn.execute("SELECT cap_id, ema FROM prior")
    }

    # 正文偶然命中无法独自决定路由，需查询与入口范围同时匹配。
    query_concepts = scopeutil.concepts(prompt)
    literal_terms = set(textutil.query_tokens(prompt))
    query_terms = literal_terms | {"cx_" + item for item in query_concepts}
    contracts = {row["cap_id"]: json.loads(row["contract"])
                 for row in conn.execute("SELECT cap_id,contract FROM scope_contract")}
    # 高频入口概念（如 build/modify/review）区分度低，不能单独把技能抬进注入档。
    primary_freq = collections.Counter(
        concept for contract in contracts.values() for concept in set(contract.get("primary", []))
    )
    ubiquitous = {
        concept for concept, count in primary_freq.items()
        if count > max(6.0, 0.065 * max(1, sum(1 for item in contracts.values() if item)))
    }
    scopes = {}
    for row in conn.execute(
        "SELECT f.cap_id, f.text FROM fts_chunk f JOIN capability c ON c.id=f.cap_id "
        "WHERE f.ord=0 AND c.enabled=1 AND c.model_invocable=1"
    ):
        scopes[row["cap_id"]] = set(row["text"].split()) - textutil.QUERY_STOP
    # ponytail: 仅折叠常规英文复数 s，复杂词形留给后续检索器。
    def singular(term: str) -> str:
        if len(term) >= 5 and term.isascii() and term.isalpha() and term.endswith("s") and not term.endswith(("ss", "us", "is")):
            return term[:-1]
        return term

    query_terms = {singular(term) for term in query_terms}
    scopes = {cid: {singular(term) for term in scope} for cid, scope in scopes.items()}
    frequency = collections.Counter(term for scope in scopes.values() for term in scope)
    scope_hits = {cid: sorted(query_terms & scopes.get(cid, set())) for cid in fused}
    # 明确的 /skill 或 $skill 指令确定本轮入口，正文提及的其它名字不扩展选择。
    command_names = set(re.findall(r"(?<![\w/])[/\$]([\w-]+)(?![\w-])", prompt.lower()))
    commanded = {cid for cid in scopes if cid.split(":")[-1] in command_names}
    coverage = {}
    reasons = {}
    checks = {}
    scored: list[tuple[str, float]] = []
    for cid, _f in fused.items():
        contract = contracts.get(cid, {})
        conf_b = _bm25_conf(bm25_map.get(cid, 0.0), cal)
        conf_v = _vec_conf(vec_map[cid]) if cid in vec_map else 0.0
        conf = max(conf_b, conf_v)
        scope = scopes.get(cid, set())
        overlap = len(scope_hits[cid])
        scope_coverage = overlap / max(1, min(len(query_terms), len(scope)))
        coverage[cid] = round(scope_coverage, 4)
        name = cid.split(":")[-1]
        explicit = scopeutil.invoked(prompt, name)
        if not explicit and name.endswith("-any"):
            explicit = scopeutil.invoked(prompt, name[:-4])
        specific_terms = sorted(scope, key=lambda t: (frequency[t], t))[:max(1, len(scope) // 2)]
        specific_hit = bool(set(scope_hits[cid]) & set(specific_terms))
        primary = set(contract.get("primary", []))
        matched_primary = query_concepts & primary
        distinctive = [concept for concept in matched_primary if concept not in ubiquitous]
        reason, checks[cid] = scopeutil.check(contract, prompt, query_concepts, literal_terms)
        requirement_hit = any(item["matched"] or item["offline_matched"] for item in checks[cid])
        requirement_count = sum(1 for item in checks[cid] if item["matched"] or item["offline_matched"])
        concept_ratio = len(matched_primary) / max(1, len(primary))
        concept_match = len(matched_primary) >= 2 and concept_ratio >= 0.4 and bool(
            distinctive or requirement_hit or len(primary) >= 3
        )
        # 单一交付物需有制作动作与另一项交付证据，不能仅凭泛化动词触发。
        deliverables = {"prototype", "web", "app", "visual", "presentation", "canvas", "document", "game", "banner"}
        focused_match = contract.get("creates_deliverable", False) and len(primary) == 1 and primary <= deliverables and primary <= query_concepts and "build" in query_concepts and bool(
            (query_concepts & deliverables) - primary
        )
        concept_match = concept_match or focused_match
        broad_gate = bool(contract.get("broad_coding")) and "coding_task" in query_concepts
        broad_strong = broad_gate and bool(matched_primary) and bool(distinctive)
        literal_match = (overlap >= 2 and scope_coverage >= 0.2 and specific_hit) or (
            overlap == len(query_terms) and len(query_terms) >= 2
        )
        if query_concepts and not matched_primary and not requirement_hit:
            literal_match = False
        scope_ok = explicit or concept_match or broad_gate or literal_match or (
            requirement_hit and bool(matched_primary)
        )
        scope_ok = scope_ok and reason is None
        if commanded and cid not in commanded:
            scope_ok = False
            reason = "explicit_other_skill"
        if not scope_ok and reason is None:
            reason = 'insufficient_scope_overlap'
        reasons[cid] = reason
        if concept_match:
            conf = max(conf, 0.55 + 0.2 * len(matched_primary) / max(1, len(primary)))
        if broad_gate:
            conf = max(conf, 0.68)
        if broad_strong:
            ratio = len(distinctive) / max(1, len(primary))
            conf = max(conf, 0.79 + 0.03 * ratio + 0.02 * conf_b)
        elif concept_match and distinctive:
            ratio = len(distinctive) / max(1, len(primary))
            conf = max(conf, 0.55 + 0.2 * len(matched_primary) / max(1, len(primary)) + 0.03 * ratio + 0.02 * conf_b)
        if requirement_hit and (matched_primary or concept_match):
            ratio = len(distinctive) / max(1, len(primary))
            conf = max(conf, 0.70 + 0.08 * conf_b + 0.02 * min(2, requirement_count) + 0.04 * ratio)
        if explicit and scope_ok:
            conf = max(conf, 0.75)
        if not scope_ok:
            conf = 0.0
        if prior.get(cid):
            conf = max(0.0, min(0.99, conf * (1.0 + 0.15 * prior[cid])))
        scored.append((cid, conf))

    scored.sort(key=lambda kv: kv[1], reverse=True)
    scored = scored[:limit]
    if not scored:
        return []

    ids = [cid for cid, _ in scored]
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, kind, name, summary, load_spec, tokens FROM capability WHERE id IN ({marks})",
        ids,
    ).fetchall()
    meta = {r["id"]: r for r in rows}

    out: list[dict[str, Any]] = []
    for cid, conf in scored:
        r = meta.get(cid)
        if not r:
            continue
        try:
            load_spec = json.loads(r["load_spec"] or "{}")
        except Exception:
            load_spec = {}
        out.append({
            "id": cid,
            "kind": r["kind"],
            "name": r["name"],
            "summary": r["summary"] or "",
            "load_spec": load_spec,
            "tokens": r["tokens"] or 0,
            "score": round(conf, 4),
            "signals": {
                "bm25": round(bm25_map.get(cid, 0.0), 3),
                "cos": round(vec_map.get(cid, 0.0), 4) if cid in vec_map else None,
                "rrf": round(fused.get(cid, 0.0), 5),
                "scope_hits": scope_hits[cid],
                "scope_coverage": coverage[cid],
                "rejected": reasons[cid],
                "requirements": checks[cid],
            },
        })
    try:  # optional精排：只在 top1/top2 分差小的模糊轮触发，见 rerank.py
        from . import rerank

        if rerank.enabled(cfg):
            out = rerank.rerank_candidates(conn, prompt, out, cfg)
    except Exception:
        pass
    return out

"""[INPUT]: 依赖 SQLite FTS5（fts_card/fts_chunk）、textutil 分词及可选向量后端。
[OUTPUT]: 提供卡片 BM25、范围/角色硬门、精确命中、启发式评分及 explain trace。
[POS]: 匹配层聚合词面、概念、角色与范围证据，供 Router 和评测调用。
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


_ROLE_VALUES = {
    "direct",
    "parent-gated",
    "subcommand",
    "always-on",
    "dispatcher",
    "mcp-tool",
}


def _bm25_query(prompt: str) -> str:
    terms = textutil.query_tokens(prompt)[:64]
    terms.extend("cx_" + item for item in sorted(scopeutil.concepts(prompt)))
    return " OR ".join('"' + term + '"' for term in terms)


def _fts_card_ready(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute("SELECT 1 FROM fts_card LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


def _capability_columns(conn: sqlite3.Connection) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute("PRAGMA table_info(capability)").fetchall()}
    except sqlite3.Error:
        return set()


def _parse_aliases(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = value
    elif isinstance(value, (str, bytes, bytearray)) and value:
        try:
            raw = json.loads(value)
        except (TypeError, ValueError, UnicodeDecodeError):
            return []
    else:
        return []
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if item is not None and str(item).strip()]


def _load_capabilities(
    conn: sqlite3.Connection, columns: set[str] | None = None
) -> dict[str, dict[str, Any]]:
    cols = set(columns) if columns is not None else _capability_columns(conn)
    if "id" not in cols:
        return {}
    select = ["id"]
    for name in ("name", "aliases", "role", "parent"):
        if name in cols:
            select.append(name)
    where = []
    if "enabled" in cols:
        where.append("enabled=1")
    if "model_invocable" in cols:
        where.append("model_invocable=1")
    sql = "SELECT " + ", ".join(select) + " FROM capability"
    if where:
        sql += " WHERE " + " AND ".join(where)
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return {}
    positions = {name: i for i, name in enumerate(select)}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = str(row[positions["id"]] or "").strip()
        if not cid:
            continue
        name = str(row[positions["name"]] or "").strip() if "name" in positions else ""
        aliases = _parse_aliases(row[positions["aliases"]]) if "aliases" in positions else []
        role = (
            str(row[positions["role"]] or "direct").strip().lower()
            if "role" in positions
            else "direct"
        )
        parent = (
            str(row[positions["parent"]] or "").strip()
            if "parent" in positions
            else ""
        )
        if role.startswith("subcommand-of:"):
            if not parent:
                parent = role.split(":", 1)[1].strip()
            role = "subcommand"
        if role == "mcp_tool":
            role = "mcp-tool"
        if role not in _ROLE_VALUES:
            role = "direct"
        out[cid] = {"name": name, "aliases": aliases, "role": role, "parent": parent}
    return out


def _allowed_ids(conn: sqlite3.Connection, columns: set[str] | None = None) -> set[str]:
    return set(_load_capabilities(conn, columns))


def _contains_exact(text: str, term: str) -> bool:
    term = textutil.norm(str(term or "")).strip()
    if not term:
        return False
    if term.isascii():
        return scopeutil.invoked(text, term)
    return term in textutil.norm(text)


def _exact_terms(cid: str, meta: dict[str, Any]) -> list[str]:
    values = []
    name = str(meta.get("name") or "").strip()
    if name:
        values.append(name)
    values.extend(meta.get("aliases") or [])
    if not values:
        values.append(cid.split(":")[-1])
    return list(dict.fromkeys(values))


def _exact_matches(prompt: str, caps: dict[str, dict[str, Any]]) -> set[str]:
    return {
        cid
        for cid, meta in caps.items()
        if any(_contains_exact(prompt, term) for term in _exact_terms(cid, meta))
    }


def _exact_hits(prompt: str, caps: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Like _exact_matches, but keeps the matched terms and drops nested ones.

    "走一遍 do-it-tdd 流程" also contains the alias "tdd", which would give
    test-driven-development the same 0.90 exact score as the skill the prompt
    actually names. The longest literal match wins; a shorter term fully
    contained in another skill's matched term no longer counts as exact.
    """
    hits: dict[str, list[str]] = {}
    for cid, meta in caps.items():
        matched = [term for term in _exact_terms(cid, meta) if _contains_exact(prompt, term)]
        if matched:
            hits[cid] = matched
    every = [textutil.norm(term).strip() for terms in hits.values() for term in terms]
    out: dict[str, list[str]] = {}
    for cid, terms in hits.items():
        kept = [
            term
            for term in terms
            if not any(
                other != textutil.norm(term).strip()
                and textutil.norm(term).strip() in other
                for other in every
            )
        ]
        if kept:
            out[cid] = kept
    return out


def _active_ids(active: dict[str, Any] | set[str] | list[str] | tuple[str, ...] | None) -> set[str]:
    if active is None:
        return set()
    if isinstance(active, dict):
        return {str(key) for key in active.keys()}
    try:
        return {str(key) for key in active}
    except TypeError:
        return set()


def _parent_is_active(
    parent: str,
    active_ids: set[str],
    caps: dict[str, dict[str, Any]],
) -> bool:
    parent = str(parent or "").strip()
    if not parent:
        return False
    p = textutil.norm(parent)
    bare = p.split(":", 1)[1] if p.startswith(("skill:", "mcp:")) else p
    expected = {p, bare, "skill:" + bare}
    active_norm = {textutil.norm(cid) for cid in active_ids}
    if expected & active_norm:
        return True
    for cid in active_ids:
        meta = caps.get(cid) or {}
        name = textutil.norm(str(meta.get("name") or ""))
        suffix = textutil.norm(str(cid.split(":")[-1]))
        if name and (name == p or name == bare or name.split(":")[-1] == bare):
            return True
        if suffix and suffix in (p, bare):
            return True
    return False


def _subcommand_explicit(prompt: str, meta: dict[str, Any]) -> bool:
    name = str(meta.get("name") or "").strip()
    aliases = meta.get("aliases") or []
    if any(_contains_exact(prompt, term) for term in [name, *aliases] if term):
        return True
    parent = str(meta.get("parent") or "").strip()
    bare_parent = parent
    if bare_parent.lower().startswith(("skill:", "mcp:")):
        bare_parent = bare_parent.split(":", 1)[1]
    if not bare_parent and name:
        if "-" in name:
            bare_parent = name.rsplit("-", 1)[0]
        elif ":" in name:
            bare_parent = name.rsplit(":", 1)[0]
    bare_parent = textutil.norm(bare_parent)
    name_n = textutil.norm(name)
    if not bare_parent or not name_n:
        return False
    children = []
    for sep in ("-", ":", " "):
        prefix = bare_parent + sep
        if name_n.startswith(prefix):
            child = name_n[len(prefix):].strip()
            if child:
                children.append(child)
    for child in children:
        if _contains_exact(prompt, f"{bare_parent}:{child}") or _contains_exact(
            prompt, f"{bare_parent} {child}"
        ):
            return True
    return False


def _role_gate(
    meta: dict[str, Any],
    prompt: str,
    active_ids: set[str],
    caps: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    role = str(meta.get("role") or "direct")
    if role == "parent-gated":
        if not _parent_is_active(meta.get("parent") or "", active_ids, caps):
            return {
                "block": True,
                "inject": False,
                "rule": role,
                "reason": "parent_not_active",
            }
    elif role == "subcommand":
        if not _subcommand_explicit(prompt, meta):
            return {
                "block": True,
                "inject": False,
                "rule": role,
                "reason": "subcommand_not_explicit",
            }
    elif role == "always-on":
        return {
            "block": False,
            "inject": False,
            "rule": role,
            "reason": "always_on_no_inject",
        }
    elif role == "dispatcher":
        return {
            "block": False,
            "inject": False,
            "rule": role,
            "reason": "dispatcher_no_inject",
        }
    return {"block": False, "inject": True, "rule": role, "reason": None}


def _command_identifiers(cid: str, meta: dict[str, Any]) -> list[str]:
    values = []
    name = str(meta.get("name") or "").strip()
    if name:
        values.append(name)
    values.extend(meta.get("aliases") or [])
    suffix = str(cid.split(":")[-1] or "").strip()
    if suffix:
        values.append(suffix)
    return [textutil.norm(value) for value in values if value]


def bm25_search(conn: sqlite3.Connection, prompt: str, limit: int = 40) -> list[tuple[str, float]]:
    """FTS5 BM25 search.

    Note: SQLite requires bm25() to run against the fts table alone (no JOIN /
    GROUP BY), so we filter and aggregate in Python afterwards.
    """
    q = _bm25_query(prompt)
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


def bm25_search_cards(
    conn: sqlite3.Connection, prompt: str, limit: int = 40
) -> list[tuple[str, float]]:
    """BM25 over the compiled card index.

    The query expression deliberately shares ``bm25_search``'s tokenization
    and concept expansion so the lexical calibration remains comparable.
    """
    if limit <= 0:
        return []
    q = _bm25_query(prompt)
    if not q:
        return []
    try:
        rows = conn.execute(
            "SELECT cap_id, bm25(fts_card) AS s FROM fts_card "
            "WHERE fts_card MATCH ? ORDER BY s LIMIT 2400",
            (q,),
        ).fetchall()
    except sqlite3.Error:
        return []

    allowed = _allowed_ids(conn)
    best: dict[str, float] = {}
    for row in rows:
        cid = str(row[0] or "")
        if not cid or cid not in allowed:
            continue
        score = -float(row[1])
        best[cid] = max(best.get(cid, 0.0), score)
    return sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:limit]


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
    active: dict[str, Any] | set[str] | None = None,
    trace: bool = False,
):
    """Return ranked candidates, optionally with a match trace."""
    cands, trace_data = search_explain(
        conn,
        prompt,
        cfg,
        embedder=embedder,
        limit=limit,
        active=active,
    )
    return (cands, trace_data) if trace else cands


def search_explain(
    conn: sqlite3.Connection,
    prompt: str,
    cfg: dict,
    embedder=None,
    limit: int = 30,
    active: dict[str, Any] | set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """返回带范围证据的 0..1 启发式分数，分数未经概率校准。"""
    cal = float((cfg.get("route") or {}).get("bm25_calibration", 10.0))
    # BM25 magnitudes scale with log(corpus size); normalise so the same
    # thresholds work on a 10-skill toy corpus and on a 1000-skill one.
    columns = _capability_columns(conn)
    try:
        n_docs = conn.execute(
            "SELECT COUNT(*) c FROM capability WHERE enabled=1"
        ).fetchone()[0]
    except sqlite3.Error:
        n_docs = 328
    cal = max(0.5, cal * math.log(max(2, n_docs) + 1) / math.log(329))
    soft_bar = float((cfg.get("route") or {}).get("hint_threshold", 0.55))
    use_cards = _fts_card_ready(conn)
    # Two lexical signals, kept separate on purpose: the compiled card is the
    # library entry (name + aliases + capability + facets + utterances), the
    # chunk index still supplies the body text. Measured on golden v2: cards
    # alone hit@1 0.557, chunks alone 0.627, max(conf) 0.637 -- body text is
    # still load-bearing, so the card adds to it instead of replacing it.
    bm25 = bm25_search(conn, prompt, limit=240)
    card = bm25_search_cards(conn, prompt, limit=max(240, int(limit))) if use_cards else []
    vec = vector_search(conn, embedder, prompt, limit=40) if embedder is not None else []

    lists = [lst for lst in (bm25, card, vec) if lst]
    fused = rrf_fuse(lists) if lists else {}
    caps = _load_capabilities(conn, columns)
    exact_hits = _exact_hits(prompt, caps)
    exact_matches = set(exact_hits)
    candidate_ids = list(fused.keys())
    for cid in sorted(exact_matches):
        if cid not in fused:
            candidate_ids.append(cid)

    trace_data: dict[str, Any] = {
        "prompt": prompt,
        "bm25_source": "fts_card+fts_chunk" if use_cards else "fts_chunk",
        "active": sorted(_active_ids(active)),
        "calibration": round(cal, 4),
        "candidates": [],
    }
    if not candidate_ids:
        return [], trace_data

    bm25_map = dict(bm25)
    card_map = dict(card)
    vec_map = dict(vec)
    # prior (EMA feedback) boosts/suppresses a capability by up to ±15%
    try:
        prior = {
            str(r[0]): float(r[1] or 0.0)
            for r in conn.execute("SELECT cap_id, ema FROM prior").fetchall()
        }
    except sqlite3.Error:
        prior = {}

    # 正文偶然命中无法独自决定路由，需查询与入口范围同时匹配。
    query_concepts = scopeutil.concepts(prompt)
    literal_terms = set(textutil.query_tokens(prompt))
    query_terms = literal_terms | {"cx_" + item for item in query_concepts}
    contracts: dict[str, dict[str, Any]] = {}
    try:
        for row in conn.execute("SELECT cap_id, contract FROM scope_contract").fetchall():
            try:
                parsed = json.loads(row[1] or "{}")
            except (TypeError, ValueError):
                parsed = {}
            contracts[str(row[0])] = parsed if isinstance(parsed, dict) else {}
    except sqlite3.Error:
        contracts = {}
    # 高频入口概念（如 build/modify/review）区分度低，不能单独把技能抬进注入档。
    primary_freq = collections.Counter(
        concept
        for contract in contracts.values()
        for concept in set(contract.get("primary", []))
    )
    ubiquitous = {
        concept for concept, count in primary_freq.items()
        if count > max(6.0, 0.065 * max(1, sum(1 for item in contracts.values() if item)))
    }
    # How many skills *require* each intent concept. Generic ones (review,
    # orchestrate, browser...) are noisy detectors and may be relaxed; rare ones
    # (prototype_keep, audit...) are the skill's discriminator and stay hard.
    requirement_freq = collections.Counter(
        req.get("concept")
        for contract in contracts.values()
        for req in contract.get("requirements", [])
        if req.get("concept")
    )
    GENERIC_INTENT_MIN = 3
    scopes: dict[str, set[str]] = {}
    try:
        for row in conn.execute(
            "SELECT f.cap_id, f.text FROM fts_chunk f JOIN capability c ON c.id=f.cap_id "
            "WHERE f.ord=0 AND c.enabled=1 AND c.model_invocable=1"
        ).fetchall():
            scopes[str(row[0])] = set(str(row[1] or "").split()) - textutil.QUERY_STOP
    except sqlite3.Error:
        scopes = {}

    # ponytail: 仅折叠常规英文复数 s，复杂词形留给后续检索器。
    def singular(term: str) -> str:
        if len(term) >= 5 and term.isascii() and term.isalpha() and term.endswith("s") and not term.endswith(("ss", "us", "is")):
            return term[:-1]
        return term

    query_terms = {singular(term) for term in query_terms}
    scopes = {cid: {singular(term) for term in scope} for cid, scope in scopes.items()}
    frequency = collections.Counter(term for scope in scopes.values() for term in scope)
    scope_hits = {
        cid: sorted(query_terms & scopes.get(cid, set())) for cid in candidate_ids
    }
    # 明确的 /skill 或 $skill 指令确定本轮入口，正文提及的其它名字不扩展选择。
    command_names = set(
        re.findall(
            r"(?<![\w/])[/\$]([\w-]+(?::[\w-]+)?)(?![\w-])",
            textutil.norm(prompt),
        )
    )
    commanded: set[str] = set()
    if command_names:
        for cid, meta in caps.items():
            identifiers = set(_command_identifiers(cid, meta))
            if command_names & identifiers:
                commanded.add(cid)
            elif meta.get("role") == "subcommand" and any(
                _subcommand_explicit(command, meta) for command in command_names
            ):
                commanded.add(cid)
    coverage: dict[str, float] = {}
    reasons: dict[str, str | None] = {}
    checks: dict[str, list[dict[str, Any]]] = {}
    gate_map: dict[str, list[dict[str, Any]]] = {}
    trace_items: list[dict[str, Any]] = []
    active_ids = _active_ids(active)
    scored: list[tuple[str, float]] = []
    name_exact_map: dict[str, bool] = {}
    for cid in candidate_ids:
        meta = caps.get(cid)
        if not meta:
            continue
        name = str(meta.get("name") or cid.split(":")[-1])
        role = str(meta.get("role") or "direct")
        contract = contracts.get(cid, {})
        conf_chunk = _bm25_conf(bm25_map.get(cid, 0.0), cal)
        conf_card = _bm25_conf(card_map.get(cid, 0.0), cal)
        conf_b = max(conf_chunk, conf_card)
        conf_v = _vec_conf(vec_map[cid]) if cid in vec_map else 0.0
        scope = scopes.get(cid, set())
        overlap = len(scope_hits.get(cid, []))
        scope_coverage = overlap / max(1, min(len(query_terms), len(scope)))
        coverage[cid] = round(scope_coverage, 4)
        explicit = scopeutil.invoked(prompt, name)
        if not explicit and name.endswith("-any"):
            explicit = scopeutil.invoked(prompt, name[:-4])
        exact_match = cid in exact_matches
        matched_exact_terms = exact_hits.get(cid, [])
        role_explicit = bool(role == "subcommand" and _subcommand_explicit(prompt, meta))
        specific_terms = sorted(scope, key=lambda t: (frequency[t], t))[:max(1, len(scope) // 2)]
        specific_hit = bool(set(scope_hits.get(cid, [])) & set(specific_terms))
        primary = set(contract.get("primary", []))
        matched_primary = query_concepts & primary
        distinctive = [concept for concept in matched_primary if concept not in ubiquitous]
        reason, checks[cid] = scopeutil.check(
            contract,
            prompt,
            query_concepts,
            literal_terms,
            explicit_names=[name, *meta.get("aliases", [])],
        )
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
        scope_evidence = (
            explicit
            or role_explicit
            or exact_match
            or concept_match
            or broad_gate
            or literal_match
            or (requirement_hit and bool(matched_primary))
        )
        # 无 chunk 的卡片条目（测试夹具/旧数据）保留卡片命中作为入口证据；
        # 有正文索引的技能必须靠查询与入口范围重叠，避免泛化卡片词单点误召回。
        if use_cards and cid in card_map and not scope and not (
            contract.get("broad_coding") and not broad_gate
        ):
            scope_evidence = True
        # Soft scope gate: a lexical hit that already reaches the hint band on
        # its own may pass a *missing* requirement, but only when every missing
        # item is a generic intent concept (review/orchestrate/browser...). A
        # missing domain/source/target stays hard, and so does a rare intent
        # that is the skill's discriminator (prototype_keep, audit...).
        # Negation, explicit exclusion, routing feedback and another commanded
        # skill still reject.
        unmatched = [
            req
            for req, chk in zip(contract.get("requirements", []), checks.get(cid, []))
            if not chk["matched"] and not chk["offline_matched"]
        ]
        generic_intent_only = bool(unmatched) and all(
            req.get("kind") == "intent"
            and req.get("concept") not in primary
            and requirement_freq.get(req.get("concept") or "", 0) >= GENERIC_INTENT_MIN
            for req in unmatched
        )
        soft_scope = bool(
            reason == "missing_required_scope"
            and use_cards
            and conf_b >= soft_bar
            and generic_intent_only
        )
        scope_ok = scope_evidence and (reason is None or soft_scope)
        if commanded and cid not in commanded:
            scope_ok = False
            reason = "explicit_other_skill"
            soft_scope = False
        if not scope_ok and reason is None:
            reason = 'insufficient_scope_overlap'
        reasons[cid] = reason
        concept_conf = 0.0
        if concept_match:
            concept_conf = max(
                concept_conf,
                0.55 + 0.2 * len(matched_primary) / max(1, len(primary)),
            )
        if broad_gate:
            concept_conf = max(concept_conf, 0.68)
        if broad_strong:
            ratio = len(distinctive) / max(1, len(primary))
            concept_conf = max(concept_conf, 0.79 + 0.03 * ratio + 0.02 * conf_b)
        elif concept_match and distinctive:
            ratio = len(distinctive) / max(1, len(primary))
            concept_conf = max(
                concept_conf,
                0.55
                + 0.2 * len(matched_primary) / max(1, len(primary))
                + 0.03 * ratio
                + 0.02 * conf_b,
            )
        if requirement_hit and (matched_primary or concept_match):
            ratio = len(distinctive) / max(1, len(primary))
            concept_conf = max(
                concept_conf,
                0.70
                + 0.08 * conf_b
                + 0.02 * min(2, requirement_count)
                + 0.04 * ratio,
            )
        # A literal hit on the skill's own name breaks ties against a hit
        # through an alias (the tdd alias group maps three names onto each
        # other; "走一遍 do-it-tdd 流程" must pick do-it-tdd, not
        # test-driven-development).
        name_exact = any(
            textutil.norm(term).strip() == textutil.norm(name).strip()
            for term in matched_exact_terms
        )
        name_exact_map[cid] = name_exact
        if exact_match or role_explicit:
            exact_conf = 0.90
        elif explicit:
            exact_conf = 0.75
        else:
            exact_conf = 0.0
        role_gate = _role_gate(meta, prompt, active_ids, caps)
        # 概念层是入口先验：词法命中已经进入提示档时最多再加 0.08，
        # 避免概念分盖过强 BM25；词法本身低于提示档时保留概念分作为入口。
        concept_eff = (
            concept_conf
            if conf_b < soft_bar
            else min(concept_conf, conf_b + 0.08)
        )
        conf = max(conf_b, conf_v, concept_eff, exact_conf)
        if not scope_ok or role_gate["block"]:
            conf = 0.0
        if prior.get(cid):
            conf = max(0.0, min(0.99, conf * (1.0 + 0.15 * prior[cid])))
        gates = []
        if reason:
            gates.append({
                "name": "G1",
                "rule": "scope",
                "reason": reason,
                "effect": "relaxed" if soft_scope else "reject",
            })
        if role_gate["reason"]:
            gates.append({
                "name": "G2",
                "rule": role_gate["rule"],
                "reason": role_gate["reason"],
                "effect": "reject" if role_gate["block"] else "no_inject",
            })
        gate_map[cid] = gates
        trace_items.append({
            "id": cid,
            "name": name,
            "role": role,
            "s1": round(conf_b, 4),
            "s2": round(concept_conf, 4),
            "s3": round(exact_conf, 4),
            "vector": round(conf_v, 4) if cid in vec_map else None,
            "score_before_gate": round(max(conf_b, conf_v, concept_eff, exact_conf), 4),
            "final": round(conf, 4),
            "injectable": bool(role_gate["inject"]),
            "candidate": not role_gate["block"],
            "rejected": None if soft_scope else reason,
            "soft_pass": soft_scope,
            "gates": gates,
            "gate": gates[0]["reason"] if gates else None,
            "signals": {
                "bm25": round(bm25_map.get(cid, 0.0), 3),
                "card_bm25": round(card_map.get(cid, 0.0), 3),
                "conf_chunk": round(conf_chunk, 4),
                "conf_card": round(conf_card, 4),
                "cos": round(vec_map.get(cid, 0.0), 4) if cid in vec_map else None,
                "rrf": round(fused.get(cid, 0.0), 5),
                "scope_hits": scope_hits.get(cid, []),
                "scope_coverage": coverage[cid],
                "concepts": sorted(matched_primary),
                "exact_terms": matched_exact_terms,
                "requirements": checks[cid],
            },
        })
        if not role_gate["block"]:
            scored.append((cid, conf))

    scored.sort(key=lambda kv: (kv[1], name_exact_map.get(kv[0], False)), reverse=True)
    scored = scored[:limit]
    trace_items.sort(
        key=lambda item: (
            item["final"],
            item["score_before_gate"],
            bool(name_exact_map.get(item["id"], False)),
            item["s1"],
            item["s2"],
            item["s3"],
        ),
        reverse=True,
    )
    trace_data["candidates"] = trace_items
    if not scored:
        return [], trace_data

    ids = [cid for cid, _ in scored]
    marks = ",".join("?" * len(ids))
    fields = ["id"]
    for field in ("kind", "name", "summary", "load_spec", "tokens"):
        if field in columns:
            fields.append(field)
    try:
        rows = conn.execute(
            f"SELECT {', '.join(fields)} FROM capability WHERE id IN ({marks})",
            ids,
        ).fetchall()
    except sqlite3.Error:
        rows = []
    positions = {field: i for i, field in enumerate(fields)}
    meta_rows: dict[str, dict[str, Any]] = {}
    for row in rows:
        meta_rows[str(row[positions["id"]])] = {
            field: row[positions[field]] for field in fields if field != "id"
        }

    out: list[dict[str, Any]] = []
    for cid, conf in scored:
        r = meta_rows.get(cid, {})
        raw_load_spec = r.get("load_spec")
        if isinstance(raw_load_spec, dict):
            load_spec = raw_load_spec
        else:
            try:
                load_spec = json.loads(raw_load_spec or "{}")
            except (TypeError, ValueError):
                load_spec = {}
        role = str((caps.get(cid) or {}).get("role") or "direct")
        out.append({
            "id": cid,
            "kind": r.get("kind") or "skill",
            "name": r.get("name") or (caps.get(cid) or {}).get("name") or cid.split(":")[-1],
            "summary": r.get("summary") or "",
            "load_spec": load_spec,
            "tokens": r.get("tokens") or 0,
            "score": round(conf, 4),
            "role": role,
            "injectable": role not in ("always-on", "dispatcher"),
            "signals": {
                "bm25": round(bm25_map.get(cid, 0.0), 3),
                "cos": round(vec_map.get(cid, 0.0), 4) if cid in vec_map else None,
                "rrf": round(fused.get(cid, 0.0), 5),
                "scope_hits": scope_hits.get(cid, []),
                "scope_coverage": coverage[cid],
                "rejected": reasons.get(cid),
                "requirements": checks.get(cid, []),
                "role": role,
                "gates": gate_map.get(cid, []),
            },
        })
    try:  # optional精排：只在 top1/top2 分差小的模糊轮触发，见 rerank.py
        from . import rerank

        if rerank.enabled(cfg):
            out = rerank.rerank_candidates(conn, prompt, out, cfg)
            trace_by_id = {item["id"]: item for item in trace_items}
            for item in out:
                trace_item = trace_by_id.get(item["id"])
                if trace_item is not None:
                    trace_item["final"] = round(float(item.get("score", 0.0)), 4)
            trace_items.sort(
                key=lambda item: (
                    item["final"],
                    item["score_before_gate"],
                    bool(name_exact_map.get(item["id"], False)),
                    item["s1"],
                    item["s2"],
                    item["s3"],
                ),
                reverse=True,
            )
    except Exception:
        pass
    return out, trace_data

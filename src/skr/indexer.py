"""[INPUT]: 依赖 scan 能力卡、SQLite 与可选向量后端。
[OUTPUT]: 提供版本化全文分块、通用开发概念词元及增量索引。
[POS]: 索引写入层，保留会话与反馈表。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from . import config as cfgmod
from . import db, library, paths, scan, scope, textutil


def skill_fingerprint(roots) -> tuple[str, list[tuple[Path, int, str]]]:
    files = scan.iter_skill_files(roots)
    # T1.4：按文件内容 hash 而不是 mtime 判定变化，改名/触碰时间不会误触发。
    bits = []
    for path, _prio, _source in sorted(files):
        try:
            digest = textutil.sha1(path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            digest = "missing"
        bits.append(f"{path}:{digest}")
    return textutil.sha1("|".join(bits)), files


def mcp_fingerprint(config_paths) -> str:
    bits = []
    for p in config_paths:
        try:
            bits.append(f"{p}:{int(p.stat().st_mtime_ns)}")
        except OSError:
            bits.append(f"{p}:missing")
    return textutil.sha1("|".join(bits))


def mcp_cache_load(conn: sqlite3.Connection) -> dict:
    out = {}
    for row in conn.execute("SELECT server, tools, ok, updated FROM mcp_cache"):
        try:
            out[row["server"]] = {
                "tools": json.loads(row["tools"] or "[]"),
                "ok": bool(row["ok"]),
                "updated": row["updated"],
            }
        except Exception:
            continue
    return out


def mcp_cache_save(conn: sqlite3.Connection, cache: dict) -> None:
    for key, val in cache.items():
        conn.execute(
            "INSERT INTO mcp_cache(server, tools, ok, updated) VALUES(?,?,?,?) "
            "ON CONFLICT(server) DO UPDATE SET tools=excluded.tools, ok=excluded.ok, updated=excluded.updated",
            (key, json.dumps(val.get("tools") or [], ensure_ascii=False), 1 if val.get("ok") else 0, val.get("updated", 0)),
        )


def _embedder_for(cfg: dict, need: bool = True):
    """Return an Embedder if vector tier is active, else None."""
    if not need:
        return None
    if not cfgmod.vector_enabled(cfg):
        return None
    try:
        from . import embed
        return embed.get_embedder(cfg)
    except Exception:
        return None


def build(
    conn: sqlite3.Connection,
    cfg: dict,
    force: bool = False,
    with_mcp: bool | None = None,
    log=None,
    return_cards: bool = False,
) -> dict:
    """Build or incrementally update the index. Idempotent."""
    t0 = time.time()
    db.init(conn)
    log = log or (lambda *a, **k: None)

    extra = list(cfgmod.get(cfg, "sources.skills", []) or [])
    roots = paths.skill_roots(extra)
    mcp_paths = paths.mcp_config_paths(list(cfgmod.get(cfg, "sources.mcp_configs", []) or []))
    with_mcp = cfgmod.get(cfg, "sources.mcp_enabled", True) if with_mcp is None else with_mcp

    fp_skills, files = skill_fingerprint(roots)
    fp_mcp = mcp_fingerprint(mcp_paths)
    index_version = "scope-contract-v10"
    rebuild_chunks = force or db.meta_get(conn, "index_version") != index_version
    fp = textutil.sha1(index_version + "|" + fp_skills + "|" + fp_mcp + f"|mcp={int(bool(with_mcp))}")
    library_ready = db.meta_get(conn, "library_version") == library.LIBRARY_VERSION

    if not rebuild_chunks and db.meta_get(conn, "fingerprint") == fp and library_ready:
        out = {"changed": False, "generation": db.generation(conn), "skills": 0,
               "mcp_tools": 0, "ms": int((time.time() - t0) * 1000)}
        if return_cards:
            out["_cards"] = library.scan_sources(conn, cfg, with_mcp=with_mcp)
        return out

    log(f"scanning {len(files)} SKILL.md from {len(roots)} roots")
    cards = scan.scan_skills(roots)

    mcp_cards: list[scan.Card] = []
    if with_mcp and mcp_paths:
        cache = mcp_cache_load(conn)
        prev_fp = db.meta_get(conn, "mcp_fingerprint") or ""
        if prev_fp != fp_mcp:
            cache = {}  # config changed: forget cached tool lists
        mcp_cards = scan.scan_mcp(
            mcp_paths,
            timeout=float(cfgmod.get(cfg, "sources.mcp_timeout_s", 3)),
            cache=cache,
        )
        mcp_cache_save(conn, cache)

    all_cards = cards + mcp_cards

    existing = {
        r["id"]: r for r in conn.execute("SELECT id, content_hash, enabled FROM capability")
    }

    changed = 0
    upserted: list[scan.Card] = []
    embedder = _embedder_for(cfg, need=True) if all_cards else None

    for card in all_cards:
        row = existing.get(card.id)
        same = bool(not rebuild_chunks and row and row["content_hash"] == card.content_hash and row["enabled"])
        conn.execute(
            """
            INSERT INTO capability(id, kind, name, summary, triggers, body_digest, load_spec,
              source, paths, content_hash, tokens, agents, model_invocable, priority, mtime, enabled)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(id) DO UPDATE SET
              kind=excluded.kind, name=excluded.name, summary=excluded.summary,
              triggers=excluded.triggers, body_digest=excluded.body_digest,
              load_spec=excluded.load_spec, source=excluded.source, paths=excluded.paths,
              content_hash=excluded.content_hash, tokens=excluded.tokens,
              agents=excluded.agents, model_invocable=excluded.model_invocable,
              priority=excluded.priority, mtime=excluded.mtime, enabled=1
            """,
            (
                card.id, card.kind, card.name, card.summary,
                json.dumps(card.triggers, ensure_ascii=False),
                card.body_digest, json.dumps(card.load_spec, ensure_ascii=False),
                card.source, json.dumps(card.paths, ensure_ascii=False),
                card.content_hash, card.tokens,
                json.dumps(card.agents), card.model_invocable, card.priority,
                card.mtime,
            ),
        )
        if not same:
            changed += 1
            upserted.append(card)

    # disable capabilities that vanished
    live_ids = {c.id for c in all_cards}
    vanished = [i for i in existing if i not in live_ids]
    for cid in vanished:
        conn.execute("UPDATE capability SET enabled=0 WHERE id=?", (cid,))

    # (re)build chunks + fts for changed cards
    for card in upserted:
        conn.execute(
            "INSERT OR REPLACE INTO scope_contract(cap_id, contract) VALUES(?,?)",
            (card.id, json.dumps(card.scope_contract, ensure_ascii=False)),
        )
        conn.execute("DELETE FROM fts_chunk WHERE cap_id=?", (card.id,))
        conn.execute("DELETE FROM chunk WHERE cap_id=?", (card.id,))
        conn.execute("DELETE FROM vector WHERE cap_id=?", (card.id,))
        for ord_, text in enumerate(card.chunks):
            cur = conn.execute(
                "INSERT INTO chunk(cap_id, ord, text, tokens) VALUES(?,?,?,?)",
                (card.id, ord_, text, textutil.approx_tokens(text)),
            )
            chunk_id = cur.lastrowid
            indexed = scope.indexed(text)
            if ord_ == 0 and card.scope_contract.get("broad_coding"):
                indexed += " cx_coding_task"
            conn.execute(
                "INSERT INTO fts_chunk(rowid, text, cap_id, ord) VALUES(?,?,?,?)",
                (chunk_id, indexed, card.id, ord_),
            )
    for cid in vanished:
        conn.execute("DELETE FROM fts_chunk WHERE cap_id=?", (cid,))
        conn.execute("DELETE FROM chunk WHERE cap_id=?", (cid,))
        conn.execute("DELETE FROM vector WHERE cap_id=?", (cid,))

    # 图书馆规则卡：按 card_hash 增量编译，和正文分块共用同一次扫描结果。
    library_stats = library.build(
        conn, cfg, cards=all_cards, only="changed", write_disk=False,
        log=log, bump=False, ensure_schema=False,
    )

    # vectors for changed cards (optional)
    vectors = 0
    if embedder is not None and upserted:
        vectors = _embed_cards(conn, embedder, [c.id for c in upserted])

    db.meta_set(conn, "index_version", index_version)
    db.meta_set(conn, "fingerprint", fp)
    db.meta_set(conn, "mcp_fingerprint", fp_mcp)
    db.meta_set(conn, "indexed_at", str(time.time()))
    db.bump_generation(conn)
    conn.commit()

    total = conn.execute("SELECT COUNT(*) AS c FROM capability WHERE enabled=1").fetchone()["c"]
    result = {
        "changed": True,
        "generation": db.generation(conn),
        "skills": sum(1 for c in all_cards if c.kind == "skill"),
        "mcp_tools": sum(1 for c in all_cards if c.kind == "mcp_tool"),
        "changed_cards": changed,
        "total": total,
        "vectors": vectors,
        "library": library_stats,
        "ms": int((time.time() - t0) * 1000),
    }
    if return_cards:
        result["_cards"] = all_cards
    return result


def _embed_cards(conn: sqlite3.Connection, embedder, cap_ids: list[str]) -> int:
    """Compute and store embeddings for the given capabilities."""
    n = 0
    for cid in cap_ids:
        rows = conn.execute(
            "SELECT id, text FROM chunk WHERE cap_id=? ORDER BY ord", (cid,)
        ).fetchall()
        if not rows:
            continue
        texts = [r["text"] for r in rows]
        try:
            vecs = embedder.embed(texts)
        except Exception:
            continue
        for row, vec in zip(rows, vecs):
            conn.execute(
                "INSERT OR REPLACE INTO vector(chunk_id, cap_id, dim, vec) VALUES(?,?,?,?)",
                (row["id"], cid, len(vec), embedder.pack(vec)),
            )
            n += 1
    return n

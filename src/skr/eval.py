"""Offline quality checks: mine a golden set from past transcripts, score the router."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from . import config as cfgmod
from . import db, paths, retrieve, textutil

GOLDEN_PATH_NAME = "golden.jsonl"


def golden_path() -> Path:
    return paths.skr_home() / GOLDEN_PATH_NAME


def _candidate_transcripts(limit_files: int = 1200) -> list[Path]:
    out: list[Path] = []
    # Claude Code: ~/.claude/projects/<project>/<session>.jsonl
    root = paths.home() / ".claude" / "projects"
    if root.exists():
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        out.extend(files[:limit_files])
    # Codex: ~/.codex/sessions/**.jsonl
    cx = paths.home() / ".codex" / "sessions"
    if cx.exists():
        out.extend(sorted(cx.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit_files])
    return out


def mine_golden(limit: int = 500, log=None) -> int:
    """Extract (user prompt -> skill actually read) pairs from transcripts."""
    log = log or (lambda *a: None)
    pairs: list[dict] = []
    seen: set[str] = set()
    for path in _candidate_transcripts():
        try:
            last_user = ""
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                mtype = rec.get("type")
                msg = rec.get("message") or {}
                if mtype == "user":
                    content = msg.get("content")
                    if isinstance(content, str):
                        last_user = content.strip()
                    elif isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and part.get("type") == "text":
                                last_user = (part.get("text") or "").strip()
                # tool_use blocks live inside assistant messages
                blocks = content_blocks(msg)
                for b in blocks:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    if str(b.get("name", "")).lower() != "read":
                        continue
                    fp = str((b.get("input") or {}).get("file_path") or "")
                    if not fp.endswith("SKILL.md") or not last_user:
                        continue
                    if not _looks_like_prompt(last_user):
                        continue
                    key = textutil.sha1(last_user + "|" + fp)
                    if key in seen:
                        continue
                    seen.add(key)
                    pairs.append({
                        "prompt": last_user[:600],
                        "skill_path": fp,
                        "skill": Path(fp).parent.name,
                    })
        except Exception:
            continue
        if len(pairs) >= limit:
            break
    if len(pairs) < 20:
        # Not enough real transcripts on this machine (most Read-SKILL events are
        # injected file contents, not human prompts). Fall back to a synthetic
        # baseline: use each skill's own summary as the query.
        log(f"only {len(pairs)} real pairs found — adding synthetic baseline")
        conn = db.connect()
        db.init(conn)
        for row in conn.execute(
            "SELECT name, summary FROM capability WHERE kind='skill' AND enabled=1 "
            "AND model_invocable=1 AND summary != '' ORDER BY name"
        ):
            q = (row["summary"] or "").strip()
            if len(q) < 8:
                continue
            key = textutil.sha1("syn|" + row["name"] + "|" + q)
            if key in seen:
                continue
            seen.add(key)
            pairs.append({"prompt": q[:300], "skill": row["name"], "skill_path": "",
                          "source": "synthetic"})

    gp = golden_path()
    gp.write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in pairs) + "\n", encoding="utf-8")
    log(f"wrote {len(pairs)} golden pairs to {gp}")
    return len(pairs)


def _looks_like_prompt(text: str) -> bool:
    """Filter out injected file contents / slash-command blobs that Claude Code
    stores as 'user' messages; only keep real human prompts."""
    t = text.strip()
    if len(t) < 4 or len(t) > 600:
        return False
    if t.startswith("#") or t.startswith("<") or t.startswith("---") or t.startswith("{"):
        return False
    low = t.lower()
    for bad in ("base directory for this skill", "skill.md", "```"):
        if bad in low:
            return False
    return True


def content_blocks(msg: dict):
    content = msg.get("content")
    if isinstance(content, list):
        return content
    return []


def _norm_name(name: str) -> str:
    return name.strip().lower().replace("_", "-").replace(" ", "-")


def run_eval(k: int = 5, log=None) -> dict:
    """Score the current router against the golden set (retrieval only)."""
    log = log or (lambda *a: None)
    gp = golden_path()
    if not gp.exists():
        raise SystemExit("no golden set yet — run: skr eval mine")
    items = []
    for line in gp.read_text(encoding="utf-8").splitlines():
        if line.strip():
            items.append(json.loads(line))
    if not items:
        raise SystemExit("golden set is empty")

    conn = db.connect()
    db.init(conn)
    cfg = cfgmod.load()

    emb = None
    try:
        from . import embed
        if cfgmod.vector_enabled(cfg):
            emb = embed.get_embedder(cfg)
    except Exception:
        emb = None

    hits1 = hits3 = hits5 = 0
    rr_sum = 0.0
    lat = []
    for it in items:
        t0 = time.perf_counter()
        cands = retrieve.search(conn, it["prompt"], cfg, embedder=emb, limit=max(10, k))
        lat.append((time.perf_counter() - t0) * 1000)
        want = _norm_name(it["skill"])
        ranks = []
        for i, c in enumerate(cands, start=1):
            nm = _norm_name(c["name"])
            if nm == want or want in nm or nm.endswith(":" + want):
                ranks.append(i)
        best = min(ranks) if ranks else 0
        if best == 1:
            hits1 += 1
        if 0 < best <= 3:
            hits3 += 1
        if 0 < best <= 5:
            hits5 += 1
        rr_sum += (1.0 / best) if best else 0.0

    n = len(items)
    lat.sort()
    res = {
        "n": n,
        "hit@1": round(hits1 / n, 3),
        "hit@3": round(hits3 / n, 3),
        "hit@5": round(hits5 / n, 3),
        "mrr": round(rr_sum / n, 3),
        "p50_ms": round(lat[len(lat) // 2], 2),
        "p95_ms": round(lat[int(len(lat) * 0.95)], 2),
    }
    log(f"eval: {res}")
    return res

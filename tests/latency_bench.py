"""[INPUT]: 只读一份索引副本（默认把 $SKR_HOME/index.db 用 sqlite backup 拷到临时目录）、golden v2 的 201 条 prompt。
[OUTPUT]: 打印 markdown 延迟表（每档 n / p50 / p95 / p99 / mean）、索引膨胀比与 lean 档依赖检查结果；--json 输出机器可读。
[POS]: T1.6 验收测量：与 decision 表无关，不写库、不进 daemon，可随时重跑。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 tests/latency_bench.py [--rounds 3] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from skr import config as cfgmod  # noqa: E402
from skr import db, policy, retrieve  # noqa: E402


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def load_prompts() -> list[str]:
    path = Path(__file__).with_name("golden_v2.jsonl")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row["prompt"] for row in rows]


def copy_index(src: Path) -> Path:
    """Live daemon may hold the DB; sqlite backup gives a consistent snapshot."""
    tmpdir = Path(tempfile.mkdtemp(prefix="skr-lat-"))
    dst = tmpdir / "index.db"
    source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return dst


def measure(conn: sqlite3.Connection, prompts: list[str], cfg: dict, rounds: int) -> dict:
    for prompt in prompts[:5]:
        retrieve.search_explain(conn, prompt, cfg)
    rows: list[dict] = []
    for _ in range(rounds):
        for prompt in prompts:
            t0 = time.perf_counter()
            cands, trace = retrieve.search_explain(conn, prompt, cfg)
            t_retrieve = (time.perf_counter() - t0) * 1000
            t1 = time.perf_counter()
            decision = policy.decide(cands, {"turn": 0, "active": {}}, cfg, prompt)
            t_decide = (time.perf_counter() - t1) * 1000
            rows.append(
                {
                    "retrieve_ms": t_retrieve,
                    "decide_ms": t_decide,
                    "total_ms": t_retrieve + t_decide,
                    "candidates": len(cands),
                    "inject": len(decision["inject"]),
                    "hint": len(decision["hint"]),
                    "source": trace.get("bm25_source"),
                }
            )
    retrieve_ms = [row["retrieve_ms"] for row in rows]
    total_ms = [row["total_ms"] for row in rows]
    return {
        "n": len(rows),
        "retrieve": {
            "p50": percentile(retrieve_ms, 50),
            "p95": percentile(retrieve_ms, 95),
            "p99": percentile(retrieve_ms, 99),
            "mean": sum(retrieve_ms) / len(retrieve_ms),
        },
        "hook": {
            "p50": percentile(total_ms, 50),
            "p95": percentile(total_ms, 95),
            "p99": percentile(total_ms, 99),
            "mean": sum(total_ms) / len(total_ms),
        },
        "inject_rate": sum(1 for row in rows if row["inject"]) / len(rows),
        "avg_candidates": sum(row["candidates"] for row in rows) / len(rows),
        "source": rows[0]["source"] if rows else None,
    }


def index_bloat(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        total = conn.execute("SELECT SUM(pgsize) FROM dbstat").fetchone()[0] or 0
        by_prefix: dict[str, int] = {}
        for name, size in conn.execute(
            "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"
        ):
            for prefix in ("fts_card", "fts_chunk", "vector", "capability"):
                if str(name).startswith(prefix):
                    by_prefix[prefix] = by_prefix.get(prefix, 0) + int(size or 0)
        cards = conn.execute("SELECT COUNT(*) FROM fts_card").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM fts_chunk").fetchone()[0]
    finally:
        conn.close()
    return {
        "db_bytes": total,
        "db_mb": round(total / 1024 ** 2, 2),
        "table_bytes": by_prefix,
        "share": {key: round(value / total, 3) for key, value in by_prefix.items()} if total else {},
        "fts_card_rows": cards,
        "fts_chunk_rows": chunks,
    }


def lean_dependency_check() -> dict:
    code = (
        "import sys;"
        "import skr.retrieve, skr.policy, skr.router;"
        "bad=sorted({'numpy','onnxruntime','tokenizers','torch'} & {m.split('.')[0] for m in sys.modules});"
        "print(','.join(bad))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["SKR_FORCE_TIER"] = "lean"
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    heavy = [item for item in (proc.stdout.strip().split(",")) if item]
    return {"ok": proc.returncode == 0 and not heavy, "heavy_imports": heavy, "stderr": proc.stderr.strip()[-400:]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--home", default=os.environ.get("SKR_HOME") or str(Path.home() / ".skr"))
    args = parser.parse_args()

    src_db = Path(args.home) / "index.db"
    if not src_db.exists():
        print(f"index not found: {src_db}", file=sys.stderr)
        return 2
    prompts = load_prompts()
    snapshot = copy_index(src_db)
    conn = db.connect(snapshot)
    base = cfgmod.load()
    standard = json.loads(json.dumps(base))
    lean = json.loads(json.dumps(base))
    lean.setdefault("footprint", {})["tier"] = "lean"
    lean.setdefault("route", {})["rerank"] = "off"

    out = {
        "home": str(src_db),
        "prompts": len(prompts),
        "rounds": args.rounds,
        "tiers": {
            cfgmod.detect_tier(standard): measure(conn, prompts, standard, args.rounds),
            "lean(forced)": measure(conn, prompts, lean, args.rounds),
        },
        "index": index_bloat(snapshot),
        "lean_deps": lean_dependency_check(),
    }
    conn.close()
    shutil.rmtree(snapshot.parent, ignore_errors=True)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(f"# 延迟与体积（{out['prompts']} 条 golden v2 × {args.rounds} 轮，索引 `{out['home']}`）\n")
    print("| 档位 | n | retrieve p50 | p95 | p99 | hook p50 | p95 | p99 | inject 率 | 候选均值 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, m in out["tiers"].items():
        print(
            f"| {name} | {m['n']} | {m['retrieve']['p50']:.1f} | {m['retrieve']['p95']:.1f} |"
            f" {m['retrieve']['p99']:.1f} | {m['hook']['p50']:.1f} | {m['hook']['p95']:.1f} |"
            f" {m['hook']['p99']:.1f} | {m['inject_rate']:.1%} | {m['avg_candidates']:.1f} |"
        )
    index = out["index"]
    print(f"\n索引：{index['db_mb']} MB，fts_card {index['fts_card_rows']} 行 / fts_chunk {index['fts_chunk_rows']} 行")
    print("  占用份额：" + ", ".join(f"{k} {v:.1%}" for k, v in index["share"].items()))
    deps = out["lean_deps"]
    print(f"lean 档重依赖：{'无' if deps['ok'] else '有 → ' + ','.join(deps['heavy_imports'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

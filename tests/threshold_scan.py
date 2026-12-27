"""[INPUT]: 只读索引副本（SKR_HOME），golden v2 的 201 条单标签 prompt。
[OUTPUT]: 打印 inject_threshold 扫描表：holdout/dev 的 top1-误注入率、top1-命中率、Clopper-Pearson 95% 上界。
[POS]: T2.6 阈值重标的可复现脚本；不改配置、不写库。
[PROTOCOL]: Update this header on change, then check AGENTS.md

SKR_HOME=/tmp/skr-eval2 PYTHONPATH=src python3 tests/threshold_scan.py
"""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from skr import config as cfgmod  # noqa: E402
from skr import db, retrieve  # noqa: E402

GRID = [0.60, 0.65, 0.70, 0.72, 0.74, 0.76, 0.78, 0.80, 0.82, 0.85, 0.88]


def clopper_pearson_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """One-sided upper bound: smallest p with P(X<=k | n,p) <= alpha."""
    def cdf(p: float) -> float:
        return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, k + 1))

    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if cdf(mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def main() -> int:
    cfg = cfgmod.load()
    conn = db.connect()
    rows = [
        json.loads(line)
        for line in (ROOT / "tests" / "golden_v2.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    buckets: dict[str, list[tuple[dict, str | None, float]]] = {"holdout": [], "dev": []}
    for item in rows:
        cands, _ = retrieve.search_explain(conn, item["prompt"], cfg)
        top = [
            c for c in cands
            if c.get("injectable", True) is not False
            and c.get("role") not in ("always-on", "dispatcher")
        ]
        name = top[0]["name"] if top else None
        score = float(top[0]["score"]) if top else 0.0
        buckets[item["split"]].append((item, name, score))
    conn.close()

    print(f"home={os.environ.get('SKR_HOME') or '~/.skr'}  n_holdout={len(buckets['holdout'])} n_dev={len(buckets['dev'])}\n")
    print("| threshold | holdout top1-wrong | holdout top1-right | holdout CP95 | dev top1-wrong | dev top1-right |")
    print("|---|---|---|---|---|---|")
    for t in GRID:
        out = []
        for split in ("holdout", "dev"):
            data = buckets[split]
            wrong = sum(1 for it, name, score in data if score >= t and name != it["skill"])
            right = sum(1 for it, name, score in data if score >= t and name == it["skill"])
            out.append((wrong, right, len(data)))
        hw, hr, hn = out[0]
        dw, dr, dn = out[1]
        print(
            f"| {t:.2f} | {hw / hn:.3f} ({hw}/{hn}) | {hr / hn:.3f} | "
            f"{clopper_pearson_upper(hw, hn):.3f} | {dw / dn:.3f} | {dr / dn:.3f} |"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

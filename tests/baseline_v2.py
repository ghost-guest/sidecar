"""[INPUT]: 只读 ~/.skr/index.db 的副本 + tests/golden_v2.jsonl。
[OUTPUT]: 打印三条基线的 hit@1/3/5（按 baseline × split × lang 分列）markdown 表。
[POS]: T0.5 固定报表；后续任何机制必须跑赢三条基线的 max。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 tests/baseline_v2.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from skr import config as cfgmod  # noqa: E402
from skr import db, paths, retrieve  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_v2.jsonl"
WORD = re.compile(r"[a-z0-9]+")


def norm_name(name: str) -> str:
    return str(name).strip().lower().replace("_", "-").replace(" ", "-")


def is_hit(candidates: list[str], target: str, k: int) -> bool:
    want = norm_name(target)
    for name in candidates[:k]:
        got = norm_name(name)
        if got == want or want in got or got.endswith(":" + want):
            return True
    return False


def load_items(path: Path) -> list[dict]:
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            items.append(json.loads(line))
    return items


def copy_db(dest: Path) -> None:
    """Never touch ~/.skr/index.db: evaluate against a temp copy."""
    src = sqlite3.connect(f"file:{paths.db_path().as_posix()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


# --------------------------------------------------------------------------
# baseline (a): naive ASCII word overlap / sqrt(summary length)
# --------------------------------------------------------------------------

def naive_rank(prompt: str, docs: list[tuple[str, str]]) -> list[str]:
    words = set(WORD.findall(prompt.lower()))
    scored: list[tuple[float, str]] = []
    for name, summary in docs:
        doc_words = set(WORD.findall(summary.lower()))
        overlap = len(words & doc_words)
        score = overlap / math.sqrt(max(1, len(doc_words)))
        scored.append((-score, name))
    scored.sort()
    return [name for _score, name in scored]


# --------------------------------------------------------------------------
# baseline (c): gates off = raw BM25 candidate layer (retrieve.bm25_search)
# --------------------------------------------------------------------------

def bm25_only_rank(conn: sqlite3.Connection, prompt: str, names: dict[str, str], limit: int = 30) -> list[str]:
    ranked = retrieve.bm25_search(conn, prompt, limit=limit)
    return [names[cid] for cid, _score in ranked if cid in names]


def current_rank(conn: sqlite3.Connection, prompt: str, cfg: dict, limit: int = 30) -> tuple[list[str], list[str]]:
    """Return (gated_ranking, unfiltered_ranking).

    `score == 0` means the candidate was rejected by the scope gate, so it is not a
    retrieval result; the unfiltered list is kept only as a reference number.
    """
    cands = retrieve.search(conn, prompt, cfg, embedder=None, limit=limit)
    return (
        [c["name"] for c in cands if float(c["score"]) > 0],
        [c["name"] for c in cands],
    )


def summarise(rows: list[dict], key: str) -> tuple[int, float, float, float]:
    n = len(rows)
    if not n:
        return 0, 0.0, 0.0, 0.0
    h1 = sum(1 for r in rows if r[key + "@1"]) / n
    h3 = sum(1 for r in rows if r[key + "@3"]) / n
    h5 = sum(1 for r in rows if r[key + "@5"]) / n
    return n, h1, h3, h5


def build_report(golden: Path) -> str:
    items = load_items(golden)
    cfg = cfgmod.load()
    rerank_state = str(cfgmod.get(cfg, "route.rerank", "off"))
    out: list[str] = []
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory) / "eval.db"
        copy_db(tmp)
        conn = db.connect(tmp)
        try:
            docs = [
                (row["name"], row["summary"] or "")
                for row in conn.execute(
                    "SELECT name, summary FROM capability WHERE kind='skill' "
                    "AND enabled=1 AND model_invocable=1 ORDER BY name"
                )
            ]
            names = {
                row["id"]: row["name"]
                for row in conn.execute(
                    "SELECT id, name FROM capability WHERE kind='skill' "
                    "AND enabled=1 AND model_invocable=1"
                )
            }
            hidden = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM capability WHERE kind='skill' AND enabled=1 "
                    "AND model_invocable=0"
                )
            }
            for item in items:
                prompt, target = item["prompt"], item["skill"]
                ranks = {
                    "naive": naive_rank(prompt, docs),
                    "bm25": bm25_only_rank(conn, prompt, names),
                }
                t0 = time.perf_counter()
                gated, raw = current_rank(conn, prompt, cfg)
                item["pipeline_ms"] = (time.perf_counter() - t0) * 1000
                item["survivors"] = len(gated)
                ranks["pipeline"] = gated
                for key, ranked_names in ranks.items():
                    for k in (1, 3, 5):
                        item[f"{key}@{k}"] = is_hit(ranked_names, target, k)
                for k in (1, 3, 5):
                    item[f"pipeline0@{k}"] = is_hit(raw, target, k)
        finally:
            conn.close()

    baselines = [
        ("naive", "a) 朴素词重叠 overlap/√摘要词数"),
        ("bm25", "c) 门控关闭 = 裸 BM25（retrieve.bm25_search）"),
        ("pipeline", "b) 现行管线 retrieve.search(embedder=None)"),
    ]
    out.append("# 三行基线（T0.5）")
    out.append("")
    out.append(
        f"golden v2：{len(items)} 条，{len({i['skill'] for i in items})} 个技能，"
        f"split×lang 见下表；候选池 = 库内 `kind='skill' AND enabled=1 AND model_invocable=1` "
        f"的 {len(docs)} 个技能（`model_invocable=0` 的 {len(hidden)} 个永远进不了候选，"
        "包含别名对里的 `tdd`）。`route.rerank` 当前取值 `" + rerank_state + "`，embedder 固定传 None。"
    )
    out.append("")
    out.append("## 按 baseline × split × lang")
    out.append("")
    out.append("| baseline | split | lang | n | hit@1 | hit@3 | hit@5 |")
    out.append("|---|---|---|---|---|---|---|")
    for key, label in baselines:
        for split in ("dev", "holdout"):
            for lang in ("zh", "en"):
                rows = [i for i in items if i["split"] == split and i["lang"] == lang]
                n, h1, h3, h5 = summarise(rows, key)
                if not n:
                    continue
                out.append(
                    f"| {label} | {split} | {lang} | {n} | {h1:.3f} | {h3:.3f} | {h5:.3f} |"
                )
    out.append("")
    out.append("## 按 baseline 总体")
    out.append("")
    out.append("| baseline | n | hit@1 | hit@3 | hit@5 |")
    out.append("|---|---|---|---|---|")
    for key, label in baselines:
        n, h1, h3, h5 = summarise(items, key)
        out.append(f"| {label} | {n} | {h1:.3f} | {h3:.3f} | {h5:.3f} |")
    out.append("")
    out.append("## 按 baseline × source")
    out.append("")
    out.append("| baseline | source | n | hit@1 | hit@3 | hit@5 |")
    out.append("|---|---|---|---|---|---|")
    for key, label in baselines:
        for source in sorted({i["source"] for i in items}):
            rows = [i for i in items if i["source"] == source]
            n, h1, h3, h5 = summarise(rows, key)
            out.append(f"| {label} | {source} | {n} | {h1:.3f} | {h3:.3f} | {h5:.3f} |")
    out.append("")
    out.append("## 对抗子集逐类（hit@1）")
    out.append("")
    out.append("| category | n | naive | bm25 | pipeline |")
    out.append("|---|---|---|---|---|")
    for category in sorted({i["category"] for i in items if i["category"].startswith("adversarial")}):
        rows = [i for i in items if i["category"] == category]
        cells = []
        for key, _label in baselines:
            cells.append(f"{sum(1 for r in rows if r[key + '@1']) / len(rows):.3f}")
        out.append(f"| {category} | {len(rows)} | " + " | ".join(cells) + " |")
    out.append("")
    pipeline_lat = sorted(i["pipeline_ms"] for i in items)
    out.append("## 参考：若把 score=0（被门控拒掉）的候选也算命中")
    out.append("")
    out.append("| split | lang | n | hit@1 | hit@3 | hit@5 |")
    out.append("|---|---|---|---|---|---|")
    for split in ("dev", "holdout"):
        for lang in ("zh", "en"):
            rows = [i for i in items if i["split"] == split and i["lang"] == lang]
            n, h1, h3, h5 = summarise(rows, "pipeline0")
            if not n:
                continue
            out.append(f"| {split} | {lang} | {n} | {h1:.3f} | {h3:.3f} | {h5:.3f} |")
    n, h1, h3, h5 = summarise(items, "pipeline0")
    out.append(f"| 全部 | 全部 | {n} | {h1:.3f} | {h3:.3f} | {h5:.3f} |")
    out.append("")
    out.append(
        "这一行只是对照：被 scope 门打到 0 分的候选既不会进 hint 也不会进 inject，"
        "把它们算成命中会**高估**现行管线，所以主表用过滤后的口径。"
    )
    out.append("")
    out.append("## 现行管线每条 query 的存活候选数（score > 0）")
    out.append("")
    buckets = {"0": 0, "1": 0, "2": 0, "3+": 0}
    for item in items:
        n = int(item["survivors"])
        buckets["3+" if n >= 3 else str(n)] += 1
    total = max(1, len(items))
    out.append("| 存活候选数 | n | 占比 |")
    out.append("|---|---|---|")
    for key in ("0", "1", "2", "3+"):
        out.append(f"| {key} | {buckets[key]} | {buckets[key] / total:.1%} |")
    out.append("")
    out.append(
        f"{buckets['0'] + buckets['1'] + buckets['2']} / {total} 条自然口语 query 上，"
        "现行管线只剩 0～2 个能进档的候选（其中 "
        f"{buckets['0']} 条一个都没有）；只有 {buckets['3+']} 条能排出 3 个以上的候选。"
        "所以现行管线的 hit@3 与 hit@5 几乎相等——不是排序偶然，而是**门控把候选池压得太小**。"
    )
    out.append("")
    out.append("## 备注")
    out.append("")
    out.append(
        "- (a) 朴素词重叠只用 ASCII 词（`[a-z0-9]+`）：纯中文 prompt 抽不出词 → 0 分，"
        "排序退化成技能名字典序；中文题里能得分的都是自带拉丁词的那些（PDF / IDA / Ghidra / p5.js / GGUF / LoRA 等）。"
        "这就是要固定的「朴素基线」行为，不是 bug。"
    )
    out.append(
        "- (c) 门控关闭用的是 `retrieve.bm25_search`（BM25 候选层，不带 scope 契约门、"
        "不带概念加权、不带 conf 映射、无向量、无 rerank）。"
        "真正的「保留 conf 映射只关 scope_ok」做不到不改 src：`scope_ok` 是 "
        "`retrieve.search` 里内联计算的，没有开关参数，本轮不改 `src/skr/`。"
    )
    out.append(
        "- (b) 现行管线：`retrieve.search(conn, prompt, cfg, embedder=None, limit=30)`，"
        f"cfg 取 `config.load()` 默认值。单条检索耗时 p50 {pipeline_lat[len(pipeline_lat) // 2]:.1f} ms / "
        f"p95 {pipeline_lat[int(len(pipeline_lat) * 0.95)]:.1f} ms（进程内、无 daemon、无向量）。"
        "只统计 `score > 0` 的候选（被 scope 门拒掉、分数为 0 的候选不算命中）。"
    )
    out.append(
        "- 父门控探针（4 条）三条基线 hit@1 全 0：`competition-*` 子技能分数确实是 0（门控生效，无注入风险），"
        "但第一名是 `ctf-sandbox` 而不是标注的 `ctf-sandbox-orchestrator`；"
        "其中 AD 证书滥用那条被 `windows-ad`（0.84）抢了第一。"
        "orchestrator 与 ctf-sandbox 谁是唯一入口需要在 T0.4 定，本报表不改标注。"
    )
    out.append(
        "- 对抗子集里 `adversarial-cross-prefix` 三条基线差异最大：朴素/裸 BM25 都能把"
        "`chrome-mcp-browser` / `browser-automation` / `computer-use` 排到第一（hit@1 = 1.000），"
        "但现行管线给的分数是 **0.0**（被 scope 契约门整体拒掉，requirements 未命中 → 判 `insufficient_scope_overlap`），"
        "hit@1 = 0。这是本轮最硬的一条证据：**门控在工具的领域词上误杀**，不是检索不到。"
    )
    out.append(
        "- `adversarial-alias` 里 `tdd` 永远不可能命中：库里 `model_invocable=0`，"
        "`retrieve.bm25_search` 的候选过滤直接把它排除；命中那条是 `do-it-tdd`（0.55/0.75）。"
        "别名归一（T0.4）之前，这类样本对现行管线是结构性失分。"
    )
    out.append(
        "- 分母口径：每个 item 只判 1 个目标技能；候选里同名/子串/`server:name` 后缀命中都算中，"
        "与 `src/skr/eval.py` 的匹配口径一致。"
    )
    out.append("")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", type=Path, default=GOLDEN)
    args = parser.parse_args()
    print(build_report(args.golden))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

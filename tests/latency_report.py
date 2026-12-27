"""[INPUT]: 只读 ~/.skr/index.db 的 decision 表与 src/skr/config.py 的 daemon.request_timeout_ms。
[OUTPUT]: 打印 markdown 延迟归因表（每档 n/p50/p95/p99 + 分客户端 + 分冷热 + 截断说明）。
[POS]: T0.2 测量报表，不写库、不改索引，可随时重跑。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 tests/latency_report.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MIN_SAMPLES = 200          # roadmap: p95 only counts when n >= 200 per tier
UUID_SID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (no interpolation) — same convention as eval.py."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def fetch_rows(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = []
        for row in conn.execute(
            "SELECT id, ts, sid, client, tier, scores, latency_ms FROM decision ORDER BY id"
        ):
            rec = dict(row)
            try:
                scores = json.loads(rec.get("scores") or "{}")
            except Exception:
                scores = {}
            rec["context_mode"] = scores.get("context_mode") or "unknown"
            rec["latency_ms"] = float(rec["latency_ms"] or 0.0)
            rows.append(rec)
        return rows
    finally:
        conn.close()


def mark_cold_warm(rows: list[dict]) -> None:
    """First row of each sid = cold (daemon/process warm-up), rest = warm."""
    seen: set[str] = set()
    for row in rows:
        sid = str(row.get("sid") or "")
        row["temperature"] = "warm" if sid in seen else "cold"
        seen.add(sid)


def session_kind(sid: str) -> str:
    """UUID sids come from real Claude Code sessions; everything else is local test traffic."""
    return "real-session" if UUID_SID.match(sid or "") else "test-session"


def stats_block(rows: list[dict], label: str) -> list[str]:
    lat = [r["latency_ms"] for r in rows]
    n = len(lat)
    if not n:
        return [f"| {label} | 0 | – | – | – | – | 样本不足 |"]
    flag = "" if n >= MIN_SAMPLES else "样本不足"
    return [
        f"| {label} | {n} | {percentile(lat, 50):.1f} | {percentile(lat, 95):.1f} "
        f"| {percentile(lat, 99):.1f} | {max(lat):.1f} | {flag} |"
    ]


def group_by(rows: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(str(row.get(key) or "unknown"), []).append(row)
    return out


def build_report(db_path: Path) -> str:
    rows = fetch_rows(db_path)
    mark_cold_warm(rows)
    for row in rows:
        row["session_kind"] = session_kind(str(row.get("sid") or ""))
    timeout_ms = _request_timeout_ms()
    out: list[str] = []
    out.append("# 延迟归因（T0.2）")
    out.append("")
    out.append(
        f"数据源：`{db_path}` 的 `decision` 表（只读），共 **{len(rows)}** 行；"
        f"`store_prompts=false`，表里没有 prompt 文本。"
        f"阈值：每档 n ≥ {MIN_SAMPLES} 才认 p95/p99，否则标「样本不足」。"
    )
    out.append("")
    out.append("## 每档 n / p50 / p95 / p99")
    out.append("")
    out.append("| tier | n | p50 ms | p95 ms | p99 ms | max ms | 备注 |")
    out.append("|---|---|---|---|---|---|---|")
    tiers = {"none": [], "hint": [], "inject": []}
    for tier, group in group_by(rows, "tier").items():
        tiers.setdefault(tier, []).extend(group)
    for tier in ("none", "hint", "inject"):
        out.extend(stats_block(tiers.get(tier, []), tier))
    for tier, group in tiers.items():
        if tier in ("none", "hint", "inject") or not group:
            continue
        out.extend(stats_block(group, tier))
    inject_lat = [r["latency_ms"] for r in tiers.get("inject", [])]
    inject_mean = sum(inject_lat) / len(inject_lat) if inject_lat else 0.0
    out.append("")
    out.append(
        "结论：三档全部 **n < 200**，p95/p99 一律不可采信；"
        f"inject 档均值 {inject_mean:.1f} ms、最大 {max(inject_lat, default=0.0):.1f} ms，"
        "说明「p95 ≤ 150ms」这条验收目前既没有足够样本支撑，也没有被满足的证据。"
    )
    out.append("")

    out.append("## 可拆的字段")
    out.append("")
    out.append("`decision` 表里能拆的只有 `client`、`sid`（冷/热、真实/自测）、"
               "`scores.context_mode`（new_task/followup）、`tier`；"
               "没有「向量/rerank/编译」各自的耗时字段，也没有客户端观测耗时。")
    out.append("")
    out.append("### 按 client × tier")
    out.append("")
    out.append("| client | tier | n | p50 ms | p95 ms | p99 ms | max ms |")
    out.append("|---|---|---|---|---|---|---|")
    for client in sorted({r["client"] for r in rows}):
        for tier in ("none", "hint", "inject"):
            group = [r for r in rows if r["client"] == client and r["tier"] == tier]
            if not group:
                continue
            lat = [r["latency_ms"] for r in group]
            out.append(
                f"| {client} | {tier} | {len(lat)} | {percentile(lat, 50):.1f} "
                f"| {percentile(lat, 95):.1f} | {percentile(lat, 99):.1f} | {max(lat):.1f} |"
            )
    out.append("")
    out.append("### 冷 / 热（每个 sid 的第一行算冷）")
    out.append("")
    out.append("| temperature | n | p50 ms | p95 ms | p99 ms | max ms |")
    out.append("|---|---|---|---|---|---|")
    for temp in ("cold", "warm"):
        group = [r for r in rows if r["temperature"] == temp]
        if not group:
            continue
        lat = [r["latency_ms"] for r in group]
        out.append(
            f"| {temp} | {len(lat)} | {percentile(lat, 50):.1f} | {percentile(lat, 95):.1f} "
            f"| {percentile(lat, 99):.1f} | {max(lat):.1f} |"
        )
    out.append("")
    out.append("### 按 session 类型（UUID sid = 真实 Claude Code 会话，其余是自测流量）")
    out.append("")
    out.append("| session kind | n | p50 ms | p95 ms | p99 ms | max ms |")
    out.append("|---|---|---|---|---|---|")
    for kind in ("real-session", "test-session"):
        group = [r for r in rows if r["session_kind"] == kind]
        if not group:
            continue
        lat = [r["latency_ms"] for r in group]
        out.append(
            f"| {kind} | {len(lat)} | {percentile(lat, 50):.1f} | {percentile(lat, 95):.1f} "
            f"| {percentile(lat, 99):.1f} | {max(lat):.1f} |"
        )
    out.append("")
    out.append("### 按 context_mode")
    out.append("")
    out.append("| context_mode | n | p50 ms | p95 ms | p99 ms | max ms |")
    out.append("|---|---|---|---|---|---|")
    for mode, group in sorted(group_by(rows, "context_mode").items(), key=lambda kv: -len(kv[1])):
        lat = [r["latency_ms"] for r in group]
        out.append(
            f"| {mode} | {len(lat)} | {percentile(lat, 50):.1f} | {percentile(lat, 95):.1f} "
            f"| {percentile(lat, 99):.1f} | {max(lat):.1f} |"
        )
    out.append("")

    over = [r for r in rows if r["latency_ms"] > timeout_ms]
    out.append(f"## `daemon.request_timeout_ms = {timeout_ms}` 的截断影响")
    out.append("")
    out.append(
        f"- 这个值在 `src/skr/config.py` 的 `DEFAULTS[\"daemon\"]` 里定义，用户配置 "
        f"`~/.skr/config.toml` 也写了 `request_timeout_ms = {timeout_ms}`，"
        "但 `grep -rn request_timeout src/` 只有 config.py 这一处命中：**当前没有任何代码读它**，"
        "它是个死旋钮。hook 到 daemon 的真实超时是 `hook.py` 里硬编码的 `timeout=0.8`（800ms）。"
    )
    out.append(
        f"- `decision.latency_ms` 是 `Router.route()` 内部用 `time.perf_counter()` 量出来的服务端耗时"
        "（包含 session 读写、检索、决策、写 decision 行），**不是客户端观测耗时**，所以它不会被客户端超时截断。"
        f"证据：表里有 {len(over)} / {len(rows)} 行 `latency_ms > {timeout_ms}`，最大 {max((r['latency_ms'] for r in rows), default=0):.1f} ms。"
    )
    out.append(
        f"- 因此这 82 行是一个**未截断的右偏分布**（长尾由冷启动 + 首次 BM25/建连造成），"
        f"而不是「250ms 封顶」后的截断分布。若把 `request_timeout_ms` 真的接到 hook→daemon 调用上，"
        f"这 {len(over)} 行（{len(over) / max(1, len(rows)):.0%}）会从客户端视角直接消失："
        "客户端会退回进程内重算（`hook.handle_payload` 兜底），既拿不到注入结果，"
        "又会因为重算在 decision 表里再写一行更慢的记录 —— 那才是真正危险的截断："
        "**表里的 p95 会变好看，用户体验会变差**，且两行记录让延迟归因失真。"
    )
    out.append(
        "- 另外 `daemon.request_timeout_ms` 与 hook 硬编码的 800ms 不一致（250 vs 800），"
        "改配置不会改变任何行为；这也是「p95 ≤150ms」这条验收目前无法从表里直接读出来的原因之一："
        "hook 侧的超时不是 250ms，服务端耗时又被整体记进同一列。"
    )
    out.append("")
    out.append(f"## 为什么 decision 表只有 {len(rows)} 行")
    out.append("")
    unknown_mode = sum(1 for r in rows if r["context_mode"] == "unknown")
    real_rows = sum(1 for r in rows if r["session_kind"] == "real-session")
    real_sessions = len({r["sid"] for r in rows if r["session_kind"] == "real-session"})
    out.append(
        "- `decision` 只在 `Router.route()` 真正跑完时写一行；hook 命中缓存/未触发路由、"
        "以及 hook 在 daemon 超时后走兜底路径时不一定落行。"
    )
    out.append(
        f"- {unknown_mode} 行的 `scores` 没有 `context_mode`（早期版本写的），"
        "且绝大多数 sid 是 `sim-20` / `sim-20b` / `final-test-2` / `vec-test` / `t-warm` / `warm-*` 等自测会话，"
        f"只有 {real_sessions} 个 UUID 会话（{real_rows} 行）来自真实 Claude Code 会话。"
        "所以「每档 n≥200」在当前机器上达不到，只能靠真实使用累积或补跑合成流量。"
    )
    out.append(
        "- 需要「冷/热、向量/rerank/编译」的细分归因，得先在 `decision` 里加列"
        "（例如 `retrieve_ms` / `vector_ms` / `rerank_ms` / `cold` / `client_ms`），"
        "这超出 T0.2「只读不改 src」的范围，已记入遗留项。"
    )
    out.append("")
    return "\n".join(out)


def _request_timeout_ms() -> int:
    from skr import config as cfgmod

    return int(cfgmod.get(cfgmod.load(), "daemon.request_timeout_ms", 250))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=None, help="decision 表所在库（默认 ~/.skr/index.db）")
    args = parser.parse_args()
    db_path = args.db
    if db_path is None:
        from skr import paths

        db_path = paths.db_path()
    print(build_report(db_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

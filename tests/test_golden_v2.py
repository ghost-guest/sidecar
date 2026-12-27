"""[INPUT]: 依赖 tests/ 下的 golden v2 数据文件与测量脚本、临时 SQLite、unittest。
[OUTPUT]: 提供 golden v2 不变量、延迟报表与基线函数的回归断言（不触碰 ~/.skr/index.db）。
[POS]: 测量层回归入口，保证 T0.1/T0.2/T0.5 的产物口径不被后续改动悄悄改坏。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import baseline_v2  # noqa: E402
import latency_report  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_v2.jsonl"
GATED = ROOT / "tests" / "golden_v2_gated.jsonl"
REPORT = ROOT / "tests" / "golden_v2_report.md"


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class GoldenV2(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = load_jsonl(GOLDEN)

    def test_shape_and_coverage(self) -> None:
        self.assertGreaterEqual(len(self.rows), 120)
        self.assertGreaterEqual(len({r["skill"] for r in self.rows}), 40)

    def test_required_fields(self) -> None:
        for row in self.rows:
            for field in ("prompt", "skill", "source", "lang", "annotator", "split", "category"):
                self.assertTrue(str(row.get(field, "")).strip(), f"missing {field} in {row}")
            self.assertIn(row["source"], {"handwritten", "mined", "adversarial"})
            self.assertIn(row["split"], {"dev", "holdout"})
            self.assertIn(row["lang"], {"zh", "en"})
            # annotated by pi-agent, with dated suffixes for later corrections
            self.assertTrue(row["annotator"].startswith("pi-agent"), row["annotator"])

    def test_prompt_is_not_the_description_copy(self) -> None:
        # old golden was 268/269 verbatim description copies; v2 must not be.
        for row in self.rows:
            self.assertLess(len(row["prompt"]), 120, row["prompt"])
            self.assertNotIn("Use when", row["prompt"])

    def test_no_duplicate_prompts(self) -> None:
        prompts = [r["prompt"] for r in self.rows]
        self.assertEqual(len(prompts), len(set(prompts)))

    def test_handwritten_and_adversarial_quota(self) -> None:
        zh = [r for r in self.rows if r["source"] == "handwritten" and r["lang"] == "zh"]
        en = [r for r in self.rows if r["source"] == "handwritten" and r["lang"] == "en"]
        adv = [r for r in self.rows if r["source"] == "adversarial"]
        self.assertGreaterEqual(len(zh), 40)
        self.assertGreaterEqual(len(en), 40)
        self.assertGreaterEqual(len(adv), 20)
        categories = {r["category"] for r in adv}
        for expected in (
            "adversarial-sibling",
            "adversarial-alias",
            "adversarial-cross-prefix",
            "adversarial-parent-gated",
        ):
            self.assertIn(expected, categories)

    def test_adversarial_pairs_are_the_real_names(self) -> None:
        by_cat: dict[str, set[str]] = {}
        for row in self.rows:
            by_cat.setdefault(row["category"], set()).add(row["skill"])
        self.assertEqual(by_cat["adversarial-sibling"], {"ida-reverse", "ghidra-reverse", "radare2"})
        self.assertEqual(
            by_cat["adversarial-alias"], {"tdd", "test-driven-development", "do-it-tdd"}
        )
        self.assertEqual(
            by_cat["adversarial-cross-prefix"],
            {"chrome-mcp-browser", "browser-automation", "computer-use"},
        )
        # ctf-sandbox is the documented thin primary for CTF/AWD prompts and
        # hands off to ctf-sandbox-orchestrator; both are valid entries.
        self.assertEqual(
            by_cat["adversarial-parent-gated"],
            {"ctf-sandbox", "ctf-sandbox-orchestrator"},
        )

    def test_holdout_is_skill_grouped_and_about_forty_percent(self) -> None:
        splits: dict[str, set[str]] = {}
        for row in self.rows:
            splits.setdefault(row["skill"], set()).add(row["split"])
        leaked = {skill: s for skill, s in splits.items() if len(s) > 1}
        self.assertEqual(leaked, {}, f"skill appears in both dev and holdout: {leaked}")
        holdout = sum(1 for r in self.rows if r["split"] == "holdout")
        self.assertGreaterEqual(holdout / len(self.rows), 0.35)
        self.assertLessEqual(holdout / len(self.rows), 0.45)

    def test_no_legacy_competition_rows_in_v2(self) -> None:
        self.assertEqual([r for r in self.rows if r["skill"].startswith("competition-")], [])

    def test_gated_file_keeps_the_forty_competition_rows(self) -> None:
        gated = load_jsonl(GATED)
        self.assertEqual(len(gated), 40)
        for row in gated:
            self.assertTrue(row["skill"].startswith("competition-"), row)
            self.assertTrue(row.get("parent_gated") is True, row)
            self.assertEqual(row.get("parent"), "ctf-sandbox-orchestrator")
            self.assertIn(row["split"], {"dev", "holdout"})

    def test_report_exists_and_has_count_tables(self) -> None:
        text = REPORT.read_text(encoding="utf-8")
        for field in ("| lang |", "| source |", "| split |", "| category |"):
            self.assertIn(field, text)
        self.assertIn("已知偏差", text)
        self.assertIn("mined", text)


class LatencyReport(unittest.TestCase):
    def test_percentile_nearest_rank(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        self.assertEqual(latency_report.percentile(values, 50), 5.0)
        self.assertEqual(latency_report.percentile(values, 95), 10.0)
        self.assertNotEqual(latency_report.percentile([], 50), latency_report.percentile([], 50))

    def test_report_on_synthetic_db_marks_underpowered_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "decision.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE decision(id INTEGER PRIMARY KEY, ts REAL, sid TEXT, client TEXT,"
                " prompt_hash TEXT, tier TEXT, scores TEXT, latency_ms REAL, used INTEGER)"
            )
            for i in range(3):
                conn.execute(
                    "INSERT INTO decision(ts, sid, client, tier, scores, latency_ms) VALUES(?,?,?,?,?,?)",
                    (1.0, "s1", "claude-code", "inject", json.dumps({"context_mode": "new_task"}),
                     10.0 * (i + 1)),
                )
            conn.execute(
                "INSERT INTO decision(ts, sid, client, tier, scores, latency_ms) VALUES(?,?,?,?,?,?)",
                (1.0, "s2", "cli", "none", "{}", 300.0),
            )
            conn.commit()
            conn.close()
            previous = os.environ.get("SKR_HOME")
            os.environ["SKR_HOME"] = directory
            try:
                report = latency_report.build_report(db)
            finally:
                if previous is None:
                    os.environ.pop("SKR_HOME", None)
                else:
                    os.environ["SKR_HOME"] = previous
        self.assertIn("| inject | 3 |", report)
        self.assertIn("样本不足", report)
        self.assertIn("request_timeout_ms", report)
        self.assertIn("250", report)

    def test_cold_warm_and_session_kind(self) -> None:
        rows = [
            {"sid": "sim-1", "latency_ms": 1.0},
            {"sid": "sim-1", "latency_ms": 2.0},
            {"sid": "7d0b1d6d-0a55-4036-8d5a-1e8dbc4cba18", "latency_ms": 3.0},
        ]
        latency_report.mark_cold_warm(rows)
        self.assertEqual([r["temperature"] for r in rows], ["cold", "warm", "cold"])
        self.assertEqual(latency_report.session_kind("sim-1"), "test-session")
        self.assertEqual(
            latency_report.session_kind("7d0b1d6d-0a55-4036-8d5a-1e8dbc4cba18"), "real-session"
        )


class BaselineHelpers(unittest.TestCase):
    def test_hit_matching(self) -> None:
        self.assertTrue(baseline_v2.is_hit(["pdf", "ocr-and-documents"], "pdf", 1))
        self.assertTrue(baseline_v2.is_hit(["GordenImage2PPTX"], "GordenImage2PPTX", 1))
        self.assertTrue(baseline_v2.is_hit(["mcp:playwright:navigate"], "navigate", 1))
        self.assertFalse(baseline_v2.is_hit(["pdf"], "ocr-and-documents", 1))

    def test_naive_rank_uses_ascii_overlap_over_sqrt_length(self) -> None:
        docs = [
            ("alpha", "convert pdf tables to spreadsheet"),      # 5 words, overlap 1 (pdf)
            ("beta", "pdf pdf pdf"),                            # 3 words, overlap 1
            ("gamma", "nothing related here at all"),           # no overlap
        ]
        ranked = baseline_v2.naive_rank("extract the pdf", docs)
        # 1/sqrt(3) > 1/sqrt(5): the shorter matching summary wins.
        self.assertEqual(ranked[0], "beta")
        self.assertEqual(ranked[-1], "gamma")

    def test_naive_rank_has_no_words_for_pure_chinese(self) -> None:
        docs = [("zeta", "convert pdf"), ("alpha", "convert pdf")]
        # A prompt with no ASCII word scores 0 against every summary -> alphabetical order.
        self.assertEqual(baseline_v2.naive_rank("帮我把这份文档转成表格", docs)[0], "alpha")


if __name__ == "__main__":
    unittest.main()

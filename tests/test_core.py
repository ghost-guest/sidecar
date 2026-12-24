"""Headless unit tests for skr core. No third-party deps required.

    PYTHONPATH=src python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from skr import config, db, indexer, paths, policy, router, scan, session, textutil  # noqa: E402

SKILL_A = """---
name: excel-helper
description: Create and edit Excel spreadsheets, convert csv to tables.
---

# Excel helper

## When to use
When the user wants to manipulate xlsx or csv tables.

## Steps
1. Read the file
2. Write the sheet
"""

SKILL_B = """---
name: manual-only
description: A manually invoked skill.
disable-model-invocation: true
---

# Manual only
Never auto-trigger.
"""

SKILL_C = """---
name: git-commit-writer
description: |
  Write conventional commit messages.
  Multi-line description block.
---

# Git commit writer

## Usage
Generate a commit message from the staged diff.
"""


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.skills = self.home / "skills"
        self.skills.mkdir()
        os.environ["SKR_HOME"] = str(self.home / ".skr")
        os.environ["SKR_ONLY_SKILLS"] = "1"
        os.environ["SKR_SKILLS_PATH"] = str(self.skills)
        for name, body in (("excel-helper", SKILL_A), ("manual-only", SKILL_B), ("git-commit-writer", SKILL_C)):
            d = self.skills / name
            d.mkdir()
            (d / "SKILL.md").write_text(body, encoding="utf-8")

        self.cfg = config.load()
        self.cfg["sources"]["mcp_enabled"] = False
        # 3-skill toy corpus has tiny BM25 magnitudes; relax thresholds so the
        # tests exercise policy/session logic, not corpus calibration.
        self.cfg["route"]["inject_threshold"] = 0.35
        self.cfg["route"]["hint_threshold"] = 0.12
        self.conn = db.connect()
        db.init(self.conn)

    def tearDown(self):
        self.conn.close()
        for k in ("SKR_HOME", "SKR_ONLY_SKILLS", "SKR_SKILLS_PATH"):
            os.environ.pop(k, None)
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    def test_frontmatter(self):
        fm, body = textutil.split_frontmatter(SKILL_C)
        self.assertEqual(fm["name"], "git-commit-writer")
        self.assertIn("Write conventional commit messages.", fm["description"])
        self.assertIn("## Usage", body)

    def test_frontmatter_disable_flag(self):
        fm, _ = textutil.split_frontmatter(SKILL_B)
        self.assertIs(fm["disable-model-invocation"], True)

    def test_cjk_tokens(self):
        toks = textutil.fts_tokens("把CSV转成图表")
        self.assertIn("csv", toks)
        self.assertIn("图表", toks)

    def test_index_and_dedupe(self):
        stats = indexer.build(self.conn, self.cfg, force=True)
        self.assertEqual(stats["skills"], 3)
        caps = conn_all(self.conn, "SELECT id, model_invocable FROM capability")
        ids = {r["id"] for r in caps}
        self.assertIn("skill:excel-helper", ids)
        manual = [r for r in caps if r["id"] == "skill:manual-only"][0]
        self.assertEqual(manual["model_invocable"], 0)

    def test_incremental_add_and_disable(self):
        indexer.build(self.conn, self.cfg, force=True)
        gen0 = db.generation(self.conn)
        # no change -> no rebuild
        stats = indexer.build(self.conn, self.cfg)
        self.assertFalse(stats["changed"])
        self.assertEqual(db.generation(self.conn), gen0)
        # add a new skill -> picked up
        d = self.skills / "pdf-reader"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: pdf-reader\ndescription: Read PDF files.\n---\n\n# PDF\n", encoding="utf-8")
        stats = indexer.build(self.conn, self.cfg)
        self.assertTrue(stats["changed"])
        self.assertIn("skill:pdf-reader", {r["id"] for r in conn_all(self.conn, "SELECT id FROM capability WHERE enabled=1")})
        # remove it -> disabled, not returned by search
        (d / "SKILL.md").unlink()
        d.rmdir()
        indexer.build(self.conn, self.cfg)
        row = conn_all(self.conn, "SELECT enabled FROM capability WHERE id='skill:pdf-reader'")
        self.assertEqual(row[0]["enabled"], 0)

    def test_route_tiers(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        d = R.route("convert this csv into a table", sid="s1")
        self.assertIn(d["tier"], ("inject", "hint"))
        self.assertTrue(any(c["id"] == "skill:excel-helper" for c in d["candidates"]))
        # manual-only skill must never be surfaced
        d2 = R.route("manual only skill please", sid="s2")
        self.assertFalse(any(c["id"] == "skill:manual-only" for c in d2["candidates"]))

    def test_sticky_session(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        d1 = R.route("convert this csv into a table", sid="s1")
        self.assertEqual(d1["tier"], "inject")
        d2 = R.route("convert this csv into a table", sid="s1")
        self.assertEqual(d2["tier"], "none")  # already mounted -> no re-injection
        self.assertTrue(d2["sticky"])
        self.assertEqual(d2["context"], "")

    def test_topic_drift_reinjects(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        R.route("convert this csv into a table", sid="s1")
        # three consecutive turns where retrieval no longer finds the skill
        R.route("totally unrelated weather question", sid="s1")
        R.route("another unrelated question about music", sid="s1")
        R.route("tell me a joke about cats", sid="s1")
        d = R.route("excel spreadsheet table", sid="s1")
        self.assertIn(d["tier"], ("inject", "hint"))

    def test_hook_payload(self):
        indexer.build(self.conn, self.cfg, force=True)
        from skr import hook

        import threading

        class St:
            pass

        st = St()
        st.router = router.Router(self.cfg, self.conn)
        st.conn = self.conn
        st.cfg = self.cfg
        st.lock = threading.Lock()
        out = hook.handle_payload(
            {"hook_event_name": "UserPromptSubmit", "session_id": "h1", "prompt": "convert this csv into a table"},
            state=st,
        )
        self.assertIn("hookSpecificOutput", out)
        self.assertIn("excel-helper", out["hookSpecificOutput"]["additionalContext"])

    def test_feedback_prior(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        R.nope("skill:excel-helper")
        row = conn_all(self.conn, "SELECT ema FROM prior WHERE cap_id='skill:excel-helper'")
        self.assertLess(row[0]["ema"], 0)

    def test_stats_and_doctor_runnable(self):
        indexer.build(self.conn, self.cfg, force=True)
        from skr import cli
        self.assertEqual(cli.main(["stats", "--json"]), 0)
        # doctor returns 1 when daemon not running, but must not crash
        rc = cli.main(["doctor", "--json"])
        self.assertIn(rc, (0, 1))


def conn_all(conn, sql):
    return [dict(r) for r in conn.execute(sql).fetchall()]


if __name__ == "__main__":
    unittest.main()

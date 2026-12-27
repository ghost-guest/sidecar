"""[INPUT]: 依赖 skr 编译/角色/迁移模块、临时目录及 unittest。
[OUTPUT]: 提供 schema 迁移、角色规则、卡片编译、增量、FTS 与磁盘视图的回归断言。
[POS]: 图书馆层回归入口，运行时行为由 verify_runtime.py 覆盖。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python -m unittest tests.test_library -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from skr import config, db, indexer, library, roles, scan, textutil  # noqa: E402

SKILL_EXCEL = """---
name: excel-helper
description: Create and edit Excel spreadsheets, convert csv to tables.
---

# Excel helper

## When to use
When the user wants to manipulate xlsx or csv tables.

## Not covered
Do not use when the file is a PDF.
"""

SKILL_ZH = """---
name: har-converter
description: 把 HAR 录制转换成 Postman collection。
---

# HAR converter

## 适用范围
浏览器抓包后的 HAR 文件转换。
"""

SKILL_COMPETITION = """---
name: competition-reverse-pwn
description: Internal downstream skill for ctf-sandbox-orchestrator.
---

# Competition reverse pwn

Use only after the parent is active.
"""

SKILL_PRINCIPLE = """---
name: principle-prove-it-works
description: Prove the change works before claiming done.
disable-model-invocation: true
---

# Prove it works
"""

SKILL_DO_IT = """---
name: do-it-tdd
description: Red test before code.
---

# Do-It TDD
"""

SKILL_TDD = """---
name: tdd
description: Use only when the user explicitly asks for TDD.
disable-model-invocation: true
---

# TDD
"""

SKILL_100X = """---
name: 100x-status
description: Where the 100x project is at.
---

# Status
"""


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.skills = self.home / "skills"
        self.skills.mkdir()
        os.environ["SKR_HOME"] = str(self.home / ".skr")
        os.environ["SKR_ONLY_SKILLS"] = "1"
        os.environ["SKR_SKILLS_PATH"] = str(self.skills)
        for name, text in (
            ("excel-helper", SKILL_EXCEL),
            ("har-converter", SKILL_ZH),
            ("competition-reverse-pwn", SKILL_COMPETITION),
            ("principle-prove-it-works", SKILL_PRINCIPLE),
            ("do-it-tdd", SKILL_DO_IT),
            ("tdd", SKILL_TDD),
            ("100x-status", SKILL_100X),
        ):
            self._write(name, text)
        self.cfg = config.load()
        self.cfg["sources"]["mcp_enabled"] = False
        self.cfg["route"]["inject_threshold"] = 0.35
        self.cfg["route"]["hint_threshold"] = 0.12
        self.conn = db.connect()
        db.init(self.conn)

    def tearDown(self):
        self.conn.close()
        for key in ("SKR_HOME", "SKR_ONLY_SKILLS", "SKR_SKILLS_PATH"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def _write(self, name: str, text: str) -> Path:
        folder = self.skills / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "SKILL.md"
        path.write_text(text, encoding="utf-8")
        return path

    # ------------------------------------------------------------------
    # T0.3 schema migration
    # ------------------------------------------------------------------
    def test_schema_migration_is_idempotent_and_measured(self):
        old_path = self.home / "old-index.db"
        conn = sqlite3.connect(old_path)
        conn.executescript("""
            CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE capability(
              id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'skill', name TEXT,
              summary TEXT, triggers TEXT, body_digest TEXT, load_spec TEXT,
              source TEXT, paths TEXT, content_hash TEXT, tokens INTEGER DEFAULT 0,
              agents TEXT DEFAULT '["*"]', model_invocable INTEGER DEFAULT 1,
              priority INTEGER DEFAULT 0, mtime REAL DEFAULT 0, enabled INTEGER DEFAULT 1
            );
        """)
        for index in range(500):
            conn.execute(
                "INSERT INTO capability(id, kind, name, summary) VALUES(?,?,?,?)",
                (f"skill:old-{index}", "skill", f"old-{index}", "legacy row"),
            )
        conn.commit()
        conn.close()

        conn = db.connect(old_path)
        first = db.init(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(capability)")}
        for name, _ddl in db.CAPABILITY_COLUMNS:
            self.assertIn(name, columns)
        self.assertIn("aliases", first["added"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM capability").fetchone()[0], 500)
        self.assertEqual(
            conn.execute("SELECT summary FROM capability WHERE id='skill:old-0'").fetchone()[0],
            "legacy row",
        )
        self.assertIsNotNone(db.meta_get(conn, "migration_ms"))
        for table in ("fts_card", "shelf", "shelf_member", "compile_log"):
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name=?", (table,)
                ).fetchone(),
                table,
            )
        migration_ms = db.meta_get(conn, "migration_ms")

        second = db.init(conn)
        self.assertEqual(second["added"], [])
        self.assertEqual(db.meta_get(conn, "migration_ms"), migration_ms)
        self.assertLess(float(migration_ms), 60_000.0)
        conn.close()

    # ------------------------------------------------------------------
    # T0.4 roles
    # ------------------------------------------------------------------
    def test_role_rules(self):
        competition = roles.classify("competition-reverse-pwn")
        self.assertEqual(competition["role"], roles.PARENT_GATED)
        self.assertEqual(competition["parent"], "ctf-sandbox-orchestrator")

        principle = roles.classify("principle-prove-it-works")
        self.assertEqual(principle["role"], roles.ALWAYS_ON)

        prototype = roles.classify("100x-status")
        self.assertEqual(prototype["role"], roles.SUBCOMMAND + "100x")
        self.assertEqual(prototype["parent"], "100x")

        do_it = roles.classify("do-it-tdd")
        self.assertEqual(do_it["role"], roles.SUBCOMMAND + "do-it-router")
        self.assertEqual(do_it["parent"], "do-it-router")
        self.assertIn("tdd", do_it["aliases"])
        self.assertIn("test-driven-development", do_it["aliases"])
        self.assertEqual(roles.classify("do-it-router")["role"], roles.DIRECT)

        tdd = roles.classify("tdd")
        self.assertEqual(tdd["role"], roles.DIRECT)
        self.assertIn("do-it-tdd", tdd["aliases"])
        self.assertIn("test-driven-development", tdd["aliases"])

        self.assertEqual(roles.classify("reverse-engineering")["role"], roles.DISPATCHER)
        self.assertEqual(roles.classify("ctf-sandbox")["role"], roles.DISPATCHER)
        self.assertEqual(
            roles.classify("ctf-sandbox-orchestrator")["role"], roles.DISPATCHER
        )
        self.assertEqual(roles.classify("x", kind="mcp_tool")["role"], roles.MCP_TOOL)

        cards = [
            {"name": "ctf-sandbox-orchestrator", "role": roles.DISPATCHER},
            {"name": "principle-prove-it-works", "role": roles.ALWAYS_ON},
            {"name": "excel-helper", "role": roles.DIRECT},
        ]
        self.assertEqual(
            [card["name"] for card in roles.mutex_candidates(cards)], ["excel-helper"]
        )

    def test_other_skills_marks_subcommand(self):
        body = "## Modes\nOther skills: saffron saffron-report\n"
        info = roles.classify("saffron-judge", body=body)
        self.assertEqual(info["role"], roles.SUBCOMMAND + "saffron")
        self.assertEqual(info["parent"], "saffron")
        self.assertEqual(
            roles.parse_other_skills(body), ["saffron", "saffron-report"]
        )

    # ------------------------------------------------------------------
    # T1.1 / T1.2 skill cards
    # ------------------------------------------------------------------
    def test_compile_skill_card_is_traceable_and_idempotent(self):
        source = {
            "source": "skill_md",
            "name": "excel-helper",
            "text": SKILL_EXCEL,
            "path": str(self.skills / "excel-helper" / "SKILL.md"),
        }
        card = library.compile_source(source)
        self.assertEqual(card.id, "skill:excel-helper")
        self.assertEqual(card.capability_en, "Create and edit Excel spreadsheets, convert csv to tables.")
        self.assertEqual(card.capability_zh, library.PENDING_LLM)
        self.assertIn("build", card.facets["action"])
        self.assertIn("convert", card.facets["action"])
        self.assertIn("spreadsheet", card.facets["object"])
        self.assertIn("excel", card.facets["tool"])
        self.assertEqual(card.negative, ["Do not use when the file is a PDF."])
        self.assertGreaterEqual(card.evidence["capability"]["offset"], 0)
        self.assertEqual(card.evidence["capability"]["text"], card.capability_en)
        self.assertIn(card.name, card.card_text)
        self.assertIn("excel", card.card_text.lower())

        again = library.compile_source(source)
        self.assertEqual(card.card_hash, again.card_hash)
        changed = library.compile_source({**source, "text": SKILL_EXCEL + "\nmore\n"})
        self.assertNotEqual(card.card_hash, changed.card_hash)

        chinese = library.compile_source({
            "source": "skill_md",
            "name": "har-converter",
            "text": SKILL_ZH,
        })
        self.assertEqual(chinese.capability_zh, "把 HAR 录制转换成 Postman collection。")
        self.assertEqual(chinese.capability_en, library.PENDING_LLM)
        self.assertIn("convert", chinese.facets["action"])
        self.assertIn("network", chinese.facets["object"])

    def test_facet_vocab_is_closed(self):
        for name, text in (
            ("excel-helper", SKILL_EXCEL),
            ("har-converter", SKILL_ZH),
            ("competition-reverse-pwn", SKILL_COMPETITION),
        ):
            card = library.compile_source({
                "source": "skill_md", "name": name, "text": text,
            })
            self.assertLessEqual(set(card.facets["action"]), library.ACTION_VOCAB)
            self.assertLessEqual(set(card.facets["object"]), library.OBJECT_VOCAB)
            self.assertLessEqual(set(card.facets["tool"]), library.TOOL_VOCAB)

    def test_every_skill_card_is_traceable_to_source(self):
        norm = lambda value: re.sub(r"\s+", " ", value or "").strip()
        sources = {
            "excel-helper": SKILL_EXCEL,
            "har-converter": SKILL_ZH,
            "competition-reverse-pwn": SKILL_COMPETITION,
            "principle-prove-it-works": SKILL_PRINCIPLE,
            "do-it-tdd": SKILL_DO_IT,
            "tdd": SKILL_TDD,
            "100x-status": SKILL_100X,
        }
        for name, text in sources.items():
            card = library.compile_source({
                "source": "skill_md", "name": name, "text": text,
            })
            blob = norm(text)
            for capability in (card.capability_zh, card.capability_en):
                if capability and capability != library.PENDING_LLM:
                    self.assertIn(norm(capability), blob, name)
            for negative in card.negative:
                self.assertIn(norm(negative), blob, name)
            for item in card.evidence.get("facets", []):
                self.assertIn(norm(item["text"]), blob, (name, item))
            capability_evidence = card.evidence.get("capability") or {}
            if capability_evidence.get("text"):
                self.assertGreaterEqual(capability_evidence["offset"], 0)
                self.assertEqual(capability_evidence["text"], card.capability_en
                                 if card.capability_en != library.PENDING_LLM
                                 else card.capability_zh)

    # ------------------------------------------------------------------
    # T1.3 MCP cards
    # ------------------------------------------------------------------
    def test_compile_mcp_card(self):
        source = {
            "source": "mcp_tool",
            "server": "jshook-full",
            "tool": {
                "name": "adb_apk_analyze",
                "description": "Analyze an APK with jadx and apktool.",
                "inputSchema": {"required": ["path"], "properties": {"path": {"type": "string"}}},
            },
        }
        card = library.compile_source(source)
        self.assertEqual(card.name, "jshook-full:adb_apk_analyze")
        self.assertEqual(card.kind, "mcp_tool")
        self.assertEqual(card.role, roles.MCP_TOOL)
        self.assertEqual(card.server, "jshook-full")
        self.assertEqual(card.params_required, ["path"])
        self.assertIn("analyze", card.facets["action"])
        self.assertIn("binary", card.facets["object"])
        self.assertIn("jadx", card.facets["tool"])
        self.assertIn("apktool", card.facets["tool"])
        self.assertEqual(library.compile_source(source).card_hash, card.card_hash)

    def test_large_mcp_server_hint_lists_at_most_three_tools(self):
        cards = [
            scan.card_from_mcp_tool(
                "jshook-full",
                {"name": f"tool_{index}", "description": "Inspect a binary."},
            )
            for index in range(60)
        ]
        library.build(self.conn, self.cfg, cards=cards, only="all", ensure_schema=False)
        hint = library.mcp_injection_text(self.conn, library.compile_source(cards[0]))
        self.assertIn("jshook-full", hint)
        self.assertIn("60 个工具", hint)
        listed = [token for token in ("tool_0", "tool_1", "tool_2", "tool_3") if token in hint]
        self.assertLessEqual(len(listed), 3)

        small = scan.card_from_mcp_tool(
            "chrome-mcp-server",
            {"name": "chrome_navigate", "description": "Open a URL in Chrome."},
        )
        library.build(self.conn, self.cfg, cards=cards + [small], only="all", ensure_schema=False)
        small_hint = library.mcp_injection_text(self.conn, library.compile_source(small))
        self.assertIn("chrome_navigate", small_hint)

    # ------------------------------------------------------------------
    # T1.4 incremental + fts_card
    # ------------------------------------------------------------------
    def test_build_incremental_and_fts_card(self):
        stats = library.build(self.conn, self.cfg, only="all")
        self.assertEqual(stats["cards"], 7)
        self.assertEqual(stats["compiled"], 7)
        self.assertEqual(stats["skipped"], 0)
        rows = self.conn.execute(
            "SELECT id, role, card_text, card_hash FROM capability WHERE enabled=1"
        ).fetchall()
        self.assertEqual(len(rows), 7)
        for row in rows:
            self.assertTrue(row["card_text"])
            self.assertTrue(row["card_hash"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM fts_card").fetchone()[0], 7
        )
        excel = next(row for row in rows if row["id"] == "skill:excel-helper")
        self.assertEqual(excel["role"], roles.DIRECT)
        competition = next(row for row in rows if row["id"] == "skill:competition-reverse-pwn")
        self.assertEqual(competition["role"], roles.PARENT_GATED)

        again = library.build(self.conn, self.cfg, only="changed")
        self.assertEqual(again["compiled"], 0)
        self.assertEqual(again["skipped"], 7)

        # 同一次构建里改一张卡：只重编一张，其余跳过。
        self._write("excel-helper", SKILL_EXCEL + "\n## Extra\n新增说明\n")
        changed = library.build(self.conn, self.cfg, only="changed")
        self.assertEqual(changed["compiled"], 1)
        self.assertEqual(changed["skipped"], 6)

        # fts_card 用卡片文本检索，不依赖正文块。
        match = textutil.match_query("convert csv spreadsheet")
        hits = {
            row["cap_id"]
            for row in self.conn.execute(
                "SELECT cap_id FROM fts_card WHERE fts_card MATCH ?", (match,)
            )
        }
        self.assertIn("skill:excel-helper", hits)

    def test_partial_scan_does_not_prune_other_cards(self):
        library.build(self.conn, self.cfg, only="all")
        excel = library.compile_source({
            "source": "skill_md",
            "name": "excel-helper",
            "text": SKILL_EXCEL,
        })
        # MCP 探测超时等不完整扫描只返回部分卡，不能删掉未扫描卡的 fts_card。
        stats = library.build(self.conn, self.cfg, cards=[excel], only="changed")
        self.assertEqual(stats["deleted"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM fts_card").fetchone()[0], 7
        )

    def test_indexer_build_populates_cards_and_prunes_deleted(self):
        stats = indexer.build(self.conn, self.cfg, force=True)
        self.assertTrue(stats["changed"])
        self.assertEqual(stats["library"]["compiled"], 7)
        self.assertEqual(db.meta_get(self.conn, "library_version"), library.LIBRARY_VERSION)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM fts_card").fetchone()[0], 7
        )

        path = self.skills / "excel-helper" / "SKILL.md"
        path.unlink()
        (path.parent).rmdir()
        changed = indexer.build(self.conn, self.cfg)
        self.assertTrue(changed["changed"])
        row = self.conn.execute(
            "SELECT enabled FROM capability WHERE id='skill:excel-helper'"
        ).fetchone()
        self.assertEqual(row["enabled"], 0)
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM fts_card WHERE cap_id='skill:excel-helper'"
            ).fetchone()
        )
        # 删一张卡不应触发全量重建：其他卡仍按原 hash 跳过。
        self.assertGreaterEqual(changed["library"]["skipped"], 6)

    # ------------------------------------------------------------------
    # T1.5 disk view
    # ------------------------------------------------------------------
    def test_disk_export_is_rebuildable(self):
        library.build(self.conn, self.cfg, only="all")
        exported = library.export_disk(self.conn)
        root = Path(exported["root"])
        card = root / "inbox" / "excel-helper" / "CARD.md"
        self.assertTrue(card.exists())
        text = card.read_text(encoding="utf-8")
        self.assertIn("role: direct", text)
        self.assertIn("## Facets", text)
        self.assertIn("spreadsheet", text)
        self.assertTrue((root / "inbox" / "CATALOG.md").exists())
        self.assertTrue((root / "CATALOG.md").exists())

        # 视图可删可重建；路由不读它。
        import shutil
        shutil.rmtree(root)
        again = library.export_disk(self.conn)
        self.assertEqual(again["cards"], exported["cards"])
        self.assertTrue(card.exists())

    # ------------------------------------------------------------------
    # CLI + stats
    # ------------------------------------------------------------------
    def test_library_cli_and_stats(self):
        from skr import cli

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main([
                "library", "build", "--only", "all", "--no-disk", "--no-mcp", "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["library"]["compiled"], 7)

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(["library", "stats", "--json"])
        self.assertEqual(code, 0)
        stats = json.loads(buffer.getvalue())
        self.assertEqual(stats["cards"], 7)
        self.assertEqual(stats["by_kind"]["skill"], 7)
        self.assertEqual(stats["field_fill"]["card_text"], 7)
        self.assertGreaterEqual(stats["zh_pending_llm"], 1)
        self.assertEqual(stats["library_version"], library.LIBRARY_VERSION)

    def test_library_build_marks_missing_fts_card(self):
        library.build(self.conn, self.cfg, only="all")
        self.conn.execute("DELETE FROM fts_card WHERE cap_id='skill:excel-helper'")
        self.conn.commit()
        stats = library.build(self.conn, self.cfg, only="changed")
        self.assertEqual(stats["compiled"], 1)
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM fts_card WHERE cap_id='skill:excel-helper'"
            ).fetchone()
        )


if __name__ == "__main__":
    unittest.main()

"""[INPUT]: 依赖 skr 匹配层、临时 SKR_HOME、临时 SQLite 与标准库 unittest。
[OUTPUT]: 覆盖卡片 BM25、精确命中、角色门和 explain trace 的匹配层回归。
[POS]: M2 T2.1-T2.4 的隔离测试入口。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from skr import cli, config, db, policy, retrieve, router, scope, session  # noqa: E402


class MatchV2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["SKR_HOME"] = str(self.root / ".skr")
        self.conn = db.connect()
        db.init(self.conn)
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(capability)")}
        for name, kind in (
            ("aliases", "TEXT"),
            ("role", "TEXT"),
            ("parent", "TEXT"),
            ("facets", "TEXT"),
            ("utterances_zh", "TEXT"),
            ("utterances_en", "TEXT"),
            ("card_text", "TEXT"),
            ("card_source", "TEXT"),
            ("card_hash", "TEXT"),
            ("prompt_version", "TEXT"),
            ("verified", "INTEGER"),
        ):
            if name not in existing:
                self.conn.execute(f"ALTER TABLE capability ADD COLUMN {name} {kind}")
        self._create_fts_card()
        self.cfg = config.load()
        self.cfg["route"]["rerank"] = "off"
        self.cfg["route"]["inject_threshold"] = 0.35
        self.cfg["route"]["hint_threshold"] = 0.05
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.environ.pop("SKR_HOME", None)
        self.tmp.cleanup()

    def _create_fts_card(self):
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fts_card'"
        ).fetchone()
        if exists:
            return
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='fts_chunk'"
        ).fetchone()
        tokenizer = re.search(r"tokenize=('(?:[^']|'')*'|\"[^\"]*\")", row[0]).group(1)
        self.conn.execute(
            f"CREATE VIRTUAL TABLE fts_card USING fts5("
            f"text, cap_id UNINDEXED, tokenize={tokenizer})"
        )

    def _add_cap(
        self,
        cid: str,
        name: str,
        card_text: str | None = "",
        *,
        aliases: list[str] | None = None,
        role: str = "direct",
        parent: str = "",
        index_card: bool = True,
    ):
        values = {
            "id": cid,
            "kind": "skill",
            "name": name,
            "summary": name,
            "triggers": "[]",
            "body_digest": "",
            "load_spec": json.dumps({"type": "read", "path": f"/tmp/{name}/SKILL.md"}),
            "source": "test",
            "paths": "[]",
            "content_hash": f"hash-{cid}",
            "tokens": 10,
            "agents": '["*"]',
            "model_invocable": 1,
            "priority": 0,
            "mtime": 0.0,
            "enabled": 1,
            "aliases": json.dumps(aliases or [], ensure_ascii=False),
            "role": role,
            "parent": parent,
            "facets": "{}",
            "utterances_zh": "[]",
            "utterances_en": "[]",
            "card_text": card_text or "",
            "card_source": "test",
            "card_hash": f"card-{cid}",
            "prompt_version": "test",
            "verified": 1,
        }
        columns = ", ".join(values)
        marks = ", ".join("?" * len(values))
        self.conn.execute(
            f"INSERT INTO capability({columns}) VALUES({marks})",
            tuple(values.values()),
        )
        if index_card and card_text:
            self.conn.execute(
                "INSERT INTO fts_card(text, cap_id) VALUES (?, ?)",
                (scope.indexed(card_text), cid),
            )
        self.conn.commit()

    def _add_chunk(self, cid: str, text: str, ord_: int = 0):
        cur = self.conn.execute(
            "INSERT INTO chunk(cap_id, ord, text, tokens) VALUES (?, ?, ?, ?)",
            (cid, ord_, text, 10),
        )
        self.conn.execute(
            "INSERT INTO fts_chunk(rowid, text, cap_id, ord) VALUES (?, ?, ?, ?)",
            (cur.lastrowid, scope.indexed(text), cid, ord_),
        )
        self.conn.commit()

    def _trace_entry(self, trace: dict, cid: str) -> dict:
        return next(item for item in trace["candidates"] if item["id"] == cid)

    def test_card_and_chunk_bm25_both_feed_candidates(self):
        self._add_cap("skill:card", "card-hit", "unique card marker alpha beta")
        self._add_cap("skill:bg-one", "bg-one", "background filler one")
        self._add_cap("skill:bg-two", "bg-two", "background filler two")
        self._add_cap(
            "skill:chunk",
            "chunk-hit",
            "unrelated card text",
            index_card=False,
        )
        self._add_chunk("skill:chunk", "unique card marker alpha beta")

        cands, trace = retrieve.search_explain(
            self.conn,
            "unique card marker alpha beta",
            self.cfg,
        )
        cards = retrieve.bm25_search_cards(
            self.conn,
            "unique card marker alpha beta",
        )

        ids = {c["id"] for c in cands}
        # Card BM25 is the library entry signal, chunk BM25 still supplies the
        # body text: both feed the candidate pool and s1 takes the max.
        self.assertIn("skill:card", ids)
        self.assertIn("skill:chunk", ids)
        self.assertEqual(cards[0][0], "skill:card")
        self.assertEqual(trace["bm25_source"], "fts_card+fts_chunk")
        entry = self._trace_entry(trace, "skill:card")
        self.assertGreater(entry["s1"], 0.0)
        self.assertGreater(entry["final"], 0.0)
        chunk_entry = self._trace_entry(trace, "skill:chunk")
        self.assertEqual(chunk_entry["signals"]["conf_card"], 0.0)
        self.assertGreaterEqual(chunk_entry["signals"]["conf_chunk"], 0.0)

    def test_missing_or_empty_fts_card_falls_back_to_legacy_bm25(self):
        self._add_cap("skill:legacy", "legacy-fallback", card_text=None, index_card=False)
        self._add_chunk("skill:legacy", "legacy fallback unique marker")
        self._add_cap("skill:bg-one", "bg-one", card_text=None, index_card=False)
        self._add_chunk("skill:bg-one", "background filler one")
        self._add_cap("skill:bg-two", "bg-two", card_text=None, index_card=False)
        self._add_chunk("skill:bg-two", "background filler two")
        self.conn.execute(
            "INSERT INTO scope_contract(cap_id, contract) VALUES (?, ?)",
            (
                "skill:legacy",
                json.dumps({
                    "name": "legacy-fallback",
                    "primary": [],
                    "requirements": [],
                    "evidence": [],
                }),
            ),
        )
        self.conn.commit()

        for label in ("missing", "empty"):
            with self.subTest(label=label):
                self.conn.execute("DROP TABLE IF EXISTS fts_card")
                if label == "empty":
                    self._create_fts_card()
                cands, trace = retrieve.search_explain(
                    self.conn,
                    "legacy fallback unique marker",
                    self.cfg,
                )
                self.assertIn("skill:legacy", {c["id"] for c in cands})
                self.assertEqual(trace["bm25_source"], "fts_chunk")
                self.assertEqual(self._trace_entry(trace, "skill:legacy")["final"] > 0, True)

    def test_exact_name_alias_is_090_with_ascii_boundary(self):
        self._add_cap(
            "skill:tdd",
            "tdd",
            "a helper card",
            aliases=["test-driven-development", "数据分析"],
        )
        for prompt in (
            "please use test-driven-development for this task",
            "请帮我做数据分析",
        ):
            with self.subTest(prompt=prompt):
                cands, trace = retrieve.search_explain(self.conn, prompt, self.cfg)
                self.assertEqual([c["id"] for c in cands], ["skill:tdd"])
                entry = self._trace_entry(trace, "skill:tdd")
                self.assertEqual(entry["s3"], 0.9)
                self.assertEqual(entry["final"], 0.9)
                self.assertTrue(entry["signals"]["exact_terms"])

        cands, _trace = retrieve.search_explain(
            self.conn,
            "please use test-driven-development-extra",
            self.cfg,
        )
        self.assertNotIn("skill:tdd", {c["id"] for c in cands})

    def test_exact_alias_satisfies_required_name_intent(self):
        self._add_cap(
            "skill:review-helper",
            "review-helper",
            "a helper card",
            aliases=["审查助手"],
        )
        contract = scope.extract("A helper.", "", "review-helper")
        self.conn.execute(
            "INSERT INTO scope_contract(cap_id, contract) VALUES (?, ?)",
            ("skill:review-helper", json.dumps(contract, ensure_ascii=False)),
        )
        self.conn.commit()

        cands, trace = retrieve.search_explain(self.conn, "请使用审查助手", self.cfg)
        self.assertEqual([c["id"] for c in cands], ["skill:review-helper"])
        entry = self._trace_entry(trace, "skill:review-helper")
        self.assertEqual(entry["s3"], 0.9)
        self.assertEqual(entry["final"], 0.9)
        self.assertEqual(entry["gates"], [])

    def test_parent_gated_requires_active_parent(self):
        self._add_cap("skill:parent", "parent-skill", "parent card")
        self._add_cap(
            "skill:gated",
            "gated-child",
            "gated child marker",
            role="parent-gated",
            parent="parent-skill",
        )
        prompt = "gated child marker"

        blocked, blocked_trace = retrieve.search_explain(self.conn, prompt, self.cfg)
        self.assertNotIn("skill:gated", {c["id"] for c in blocked})
        blocked_entry = self._trace_entry(blocked_trace, "skill:gated")
        self.assertFalse(blocked_entry["candidate"])
        self.assertIn("parent_not_active", json.dumps(blocked_entry["gates"]))

        allowed, allowed_trace = retrieve.search_explain(
            self.conn,
            prompt,
            self.cfg,
            active={"skill:parent-skill": {"used": 1}},
        )
        self.assertIn("skill:gated", {c["id"] for c in allowed})
        allowed_entry = self._trace_entry(allowed_trace, "skill:gated")
        self.assertTrue(allowed_entry["candidate"])
        self.assertEqual(allowed_entry["gates"], [])

    def test_router_reads_parent_active_from_session(self):
        self._add_cap("skill:parent", "parent-skill", "parent card")
        self._add_cap(
            "skill:gated",
            "gated-child",
            "gated child marker",
            role="parent-gated",
            parent="parent-skill",
        )
        session.save(
            self.conn,
            "active-parent",
            "cli",
            "",
            {
                "turn": 1,
                "active": {"skill:parent-skill": {"used": 1, "turns": 0}},
                "pending": {},
                "task_anchor": "initial task",
                "cwd": "",
            },
        )

        result = router.Router(self.cfg, self.conn).route(
            "继续 gated child marker",
            sid="active-parent",
            explain=True,
        )
        self.assertIn("skill:gated", {c["id"] for c in result["candidates"]})
        entry = self._trace_entry(result["trace"], "skill:gated")
        self.assertTrue(entry["candidate"])
        self.assertEqual(entry["gates"], [])

    def test_subcommand_requires_explicit_invocation(self):
        self._add_cap("skill:tool", "tool", "tool base card")
        self._add_cap(
            "skill:tool-status",
            "tool-status",
            "status report marker",
            role="subcommand",
            parent="tool",
        )

        blocked, blocked_trace = retrieve.search_explain(
            self.conn, "show status report marker", self.cfg
        )
        self.assertNotIn("skill:tool-status", {c["id"] for c in blocked})
        blocked_entry = self._trace_entry(blocked_trace, "skill:tool-status")
        self.assertIn("subcommand_not_explicit", json.dumps(blocked_entry["gates"]))

        for prompt in ("use tool status", "use tool:status", "use tool-status"):
            with self.subTest(prompt=prompt):
                allowed, allowed_trace = retrieve.search_explain(
                    self.conn, prompt, self.cfg
                )
                self.assertIn("skill:tool-status", {c["id"] for c in allowed})
                entry = self._trace_entry(allowed_trace, "skill:tool-status")
                self.assertTrue(entry["candidate"])
                self.assertEqual(entry["gates"], [])

    def test_always_on_dispatcher_not_injectable_but_mcp_tool_is(self):
        self._add_cap(
            "skill:always",
            "always-skill",
            "always on reminder marker",
            role="always-on",
        )
        self._add_cap(
            "skill:dispatch",
            "dispatch-skill",
            "dispatcher route marker",
            role="dispatcher",
        )
        self._add_cap(
            "mcp:demo:search",
            "demo:search",
            "mcp tool marker",
            role="mcp-tool",
        )
        prompt = "always on reminder marker dispatcher route marker mcp tool marker"
        cands, trace = retrieve.search_explain(self.conn, prompt, self.cfg)
        by_id = {c["id"]: c for c in cands}
        self.assertIn("skill:always", by_id)
        self.assertIn("skill:dispatch", by_id)
        self.assertIn("mcp:demo:search", by_id)

        for cid, reason in (
            ("skill:always", "always_on_no_inject"),
            ("skill:dispatch", "dispatcher_no_inject"),
        ):
            entry = self._trace_entry(trace, cid)
            self.assertFalse(entry["injectable"])
            self.assertIn(reason, json.dumps(entry["gates"]))
        mcp_entry = self._trace_entry(trace, "mcp:demo:search")
        self.assertTrue(mcp_entry["injectable"])
        self.assertEqual(mcp_entry["gates"], [])

        cfg = json.loads(json.dumps(self.cfg))
        cfg["route"]["inject_threshold"] = 0.01
        cfg["route"]["hint_threshold"] = 0.01
        decision = policy.decide(cands, {"turn": 0, "active": {}}, cfg, prompt)
        injected = {c["id"] for c in decision["inject"]}
        hinted = {c["id"] for c in decision["hint"]}
        self.assertNotIn("skill:always", injected)
        self.assertNotIn("skill:dispatch", injected)
        self.assertIn("skill:always", hinted)
        self.assertIn("skill:dispatch", hinted)

    def test_scope_negative_gate_still_rejects_card_hit(self):
        self._add_cap(
            "skill:excluded",
            "excluded-skill",
            "forbidden marker special alpha beta",
        )
        contract = scope.extract(
            "A helper.",
            "## Not covered\nforbidden marker special alpha beta\n",
            "excluded-skill",
        )
        self.conn.execute(
            "INSERT INTO scope_contract(cap_id, contract) VALUES (?, ?)",
            ("skill:excluded", json.dumps(contract, ensure_ascii=False)),
        )
        self.conn.commit()

        cands, trace = retrieve.search_explain(
            self.conn,
            "forbidden marker special alpha beta",
            self.cfg,
        )
        self.assertIn("skill:excluded", {c["id"] for c in cands})
        entry = self._trace_entry(trace, "skill:excluded")
        self.assertEqual(entry["final"], 0.0)
        self.assertIn("excluded_scope", json.dumps(entry["gates"]))
        self.assertIn("G1", json.dumps(entry["gates"]))

    def _add_contract(self, cid: str, requirements: list[dict], primary: list[str] | None = None) -> None:
        contract = {
            "primary": primary or [],
            "requirements": [
                {
                    "kind": req["kind"],
                    "any": req.get("any", []),
                    "concept": req.get("concept"),
                    "evidence": {"role": "positive", "line": 1, "section": "", "text": "test"},
                }
                for req in requirements
            ],
            "evidence": [],
            "offline_inputs": [],
        }
        self.conn.execute(
            "INSERT OR REPLACE INTO scope_contract(cap_id, contract) VALUES (?, ?)",
            (cid, json.dumps(contract, ensure_ascii=False)),
        )
        self.conn.commit()

    def test_soft_scope_relaxes_missing_generic_intent_on_lexical_hit(self):
        for i in range(3):
            self._add_cap(f"skill:peer{i}", f"peer-{i}", f"peer filler {i}")
            self._add_contract(f"skill:peer{i}", [{"kind": "intent", "concept": "review"}])
        self._add_cap("skill:target", "target-skill", "alpha beta gamma delta")
        self._add_contract("skill:target", [{"kind": "intent", "concept": "review"}])

        cands, trace = retrieve.search_explain(
            self.conn, "alpha beta gamma delta", self.cfg
        )
        entry = self._trace_entry(trace, "skill:target")
        self.assertGreater(entry["final"], 0.0)
        self.assertTrue(entry["soft_pass"])
        self.assertIsNone(entry["rejected"])
        self.assertIn("relaxed", json.dumps(entry["gates"]))

    def test_soft_scope_keeps_domain_requirement_hard(self):
        self._add_cap("skill:domain", "domain-skill", "alpha beta gamma delta")
        self._add_contract("skill:domain", [{"kind": "domain", "any": ["CedarCloud"]}])

        cands, trace = retrieve.search_explain(
            self.conn, "alpha beta gamma delta", self.cfg
        )
        entry = self._trace_entry(trace, "skill:domain")
        self.assertEqual(entry["final"], 0.0)
        self.assertFalse(entry["soft_pass"])
        self.assertIn("missing_required_scope", json.dumps(entry["gates"]))

    def test_soft_scope_keeps_rare_intent_hard(self):
        self._add_cap("skill:rare", "rare-skill", "alpha beta gamma delta")
        self._add_contract("skill:rare", [{"kind": "intent", "concept": "prototype_keep"}])

        cands, trace = retrieve.search_explain(
            self.conn, "alpha beta gamma delta", self.cfg
        )
        entry = self._trace_entry(trace, "skill:rare")
        self.assertEqual(entry["final"], 0.0)
        self.assertFalse(entry["soft_pass"])
        self.assertIn("missing_required_scope", json.dumps(entry["gates"]))

    def test_soft_scope_does_not_relax_primary_intent(self):
        for i in range(3):
            self._add_cap(f"skill:peer{i}", f"peer-{i}", f"peer filler {i}")
            self._add_contract(f"skill:peer{i}", [{"kind": "intent", "concept": "review"}])
        self._add_cap("skill:target", "target-skill", "alpha beta gamma delta")
        self._add_contract(
            "skill:target",
            [{"kind": "intent", "concept": "review"}],
            primary=["review"],
        )

        cands, trace = retrieve.search_explain(
            self.conn, "alpha beta gamma delta", self.cfg
        )
        entry = self._trace_entry(trace, "skill:target")
        self.assertEqual(entry["final"], 0.0)
        self.assertFalse(entry["soft_pass"])
        self.assertIn("missing_required_scope", json.dumps(entry["gates"]))

    def test_card_only_hit_cannot_bypass_scope_for_chunk_backed_skill(self):
        self._add_cap("skill:noise", "noise", "alpha beta gamma delta")
        self._add_chunk("skill:noise", "unrelated chunk words")

        cands, trace = retrieve.search_explain(
            self.conn, "alpha beta gamma delta", self.cfg
        )
        entry = self._trace_entry(trace, "skill:noise")
        self.assertEqual(entry["final"], 0.0)
        self.assertIn("insufficient_scope_overlap", json.dumps(entry["gates"]))

    def test_name_exact_beats_alias_exact_on_tie(self):
        self._add_cap(
            "skill:tdd-a",
            "test-driven-development",
            "alpha beta gamma",
            aliases=["tdd", "do-it-tdd"],
        )
        self._add_cap(
            "skill:tdd-b",
            "do-it-tdd",
            "alpha beta gamma",
            aliases=["tdd", "test-driven-development"],
        )

        cands, trace = retrieve.search_explain(
            self.conn, "走一遍 do-it-tdd 流程", self.cfg
        )
        self.assertEqual(cands[0]["name"], "do-it-tdd")
        self.assertTrue(self._trace_entry(trace, "skill:tdd-b")["s3"] > 0.0)

    def test_router_and_cli_explain_expose_dimensions_and_gates(self):
        self._add_cap("skill:explain", "explain-skill", "explain trace unique phrase")
        R = router.Router(self.cfg, self.conn)
        result = R.route(
            "explain trace unique phrase",
            sid="explain",
            explain=True,
        )
        self.assertIn("trace", result)
        entry = self._trace_entry(result["trace"], "skill:explain")
        for key in ("s1", "s2", "s3", "final", "gates"):
            self.assertIn(key, entry)

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = cli.main(["route", "--explain", "explain trace unique phrase"])
        self.assertEqual(rc, 0)
        rendered = output.getvalue()
        for marker in ("S1=", "S2=", "S3=", "final=", "gate="):
            self.assertIn(marker, rendered)


if __name__ == "__main__":
    unittest.main()

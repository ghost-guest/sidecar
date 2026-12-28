"""[INPUT]: 依赖 skr 核心模块、临时目录及 unittest。
[OUTPUT]: 提供隔离索引、范围门控和会话状态的回归断言。
[POS]: 核心回归入口，运行时回放由 verify_runtime.py 提供。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import tomllib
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

    def test_skill_chunks_include_the_entire_body(self):
        body = "---\nname: long-skill\ndescription: A long skill.\n---\n\n" + "\n\n".join(
            f"## Section {i}\n\nunique marker sectiontoken{i} content" for i in range(1, 12)
        )
        path = self.skills / "long-skill" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(body, encoding="utf-8")

        card = scan.card_from_skill(path, 0, "test")

        indexed = " ".join(card.chunks)
        self.assertIn("sectiontoken11", indexed)
        self.assertGreater(len(card.chunks), 6)
        indexer.build(self.conn, self.cfg, force=True)
        stored = " ".join(r[0] for r in self.conn.execute(
            "SELECT text FROM chunk WHERE cap_id='skill:long-skill' ORDER BY ord"
        ))
        self.assertIn("sectiontoken11", stored)
        self.assertTrue(self.conn.execute(
            "SELECT 1 FROM fts_chunk WHERE fts_chunk MATCH 'sectiontoken11'"
        ).fetchone())
        self.conn.execute("DELETE FROM meta WHERE k='index_version'")
        self.conn.execute("DELETE FROM chunk WHERE cap_id='skill:long-skill' AND ord>3")
        self.conn.commit()
        self.assertTrue(indexer.build(self.conn, self.cfg)["changed"])
        self.assertGreater(self.conn.execute(
            "SELECT count(*) FROM chunk WHERE cap_id='skill:long-skill'"
        ).fetchone()[0], 6)

    def test_scope_rejects_incidental_body_matches(self):
        path = self.skills / "rec2postman" / "SKILL.md"
        path.parent.mkdir()
        path.write_text(
            "---\nname: rec2postman\ndescription: 浏览器录制 capture.json HAR 转成 Postman collection\n---\n"
            "## Troubleshooting\n开发项目 修复下 改为日出的背景 Three.js 日落海边 回归测试\n",
            encoding="utf-8",
        )
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        for prompt in (
            "开发一个 Three.js 日落海边项目", "修复下，改为日出的背景", "修复 Python 项目并补齐回归测试",
            "rec2postman 这个肯定不对，适用于录制脚本转为postman，开发项目不能路由到rec2postman",
        ):
            with self.subTest(prompt=prompt):
                d = R.route(prompt, sid=prompt)
                self.assertNotIn("rec2postman", [c["name"] for c in d["inject"] + d["hint"]])
        d = R.route("浏览器录制 capture.json HAR 转成 Postman collection", sid="positive")
        self.assertIn("rec2postman", [c["name"] for c in d["inject"] + d["hint"]])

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
        R.mark_loaded("s1", "skill:excel-helper")
        d2 = R.route("convert this csv into a table", sid="s1")
        self.assertEqual(d2["tier"], "none")  # already mounted -> no re-injection
        self.assertTrue(d2["sticky"])
        self.assertEqual(d2["context"], "")

    def test_short_followup_keeps_verified_skill_context(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        first = R.route("convert this csv into a table", sid="followup")
        self.assertTrue(first["inject"])
        cap_id = first["inject"][0]["id"]
        R.mark_loaded("followup", cap_id)

        second = R.route("add a totals row", sid="followup")

        self.assertEqual(second["tier"], "none")
        self.assertIn(cap_id, [item["id"] for item in second["sticky"]])

    def test_unverified_injection_does_not_become_sticky(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        first = R.route("convert this csv into a table", sid="unverified")
        self.assertTrue(first["inject"])

        second = R.route("totally unrelated weather question", sid="unverified")

        self.assertFalse(second["sticky"])

    def test_two_turn_sunrise_hook_and_topic_reset(self):
        import threading
        from types import SimpleNamespace
        from skr import hook
        from evaluate_routing import SUNSET, SUNRISE

        for name, description, body in (
            ("three-scene", "Three.js 日落海边 实时 3D 场景 海面 太阳 地平线 渐变天空 海浪动画 页面", "日出背景"),
            ("rec2postman", "浏览器录制 capture.json HAR 转成 Postman collection", SUNSET + SUNRISE),
        ):
            folder = self.skills / name
            folder.mkdir()
            (folder / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {description}\n---\n## Details\n{body}", encoding="utf-8"
            )
        indexer.build(self.conn, self.cfg, force=True)
        st = SimpleNamespace(router=router.Router(self.cfg, self.conn), conn=self.conn,
                             cfg=self.cfg, lock=threading.RLock())
        base = {"session_id": "sunrise", "cwd": str(self.skills)}
        first = hook.handle_payload({**base, "prompt": SUNSET}, state=st)
        self.assertIn("three-scene", first["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("rec2postman", first["hookSpecificOutput"]["additionalContext"])
        hook.handle_payload({**base, "hook_event_name": "PostToolUse", "tool_name": "Read",
                             "tool_input": {"file_path": str(self.skills / "three-scene" / "SKILL.md")}}, state=st)
        hook.handle_payload({**base, "prompt": SUNRISE}, state=st)
        state = session.load(self.conn, "sunrise")
        self.assertEqual(state["context_mode"], "followup")
        self.assertIn("skill:three-scene", state["active"])
        last = json.loads(self.conn.execute(
            "SELECT scores FROM decision WHERE sid='sunrise' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0])
        self.assertIn("skill:three-scene", last["sticky"])
        self.assertNotIn("skill:rec2postman", last["inject"] + last["hint"] + last["sticky"])
        st.router.route("新任务，把 HAR 转成 Postman collection", sid="sunrise")
        self.assertNotIn("skill:three-scene", session.load(self.conn, "sunrise")["active"])
        st.router.route(SUNRISE, sid="other-session")
        self.assertEqual(session.load(self.conn, "other-session")["context_mode"], "new_task")

    def test_loaded_feedback_preserves_workspace_and_isolation(self):
        from skr import hook
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        R.route("convert this csv into a table", sid="workspace", client="test-host", cwd="D:/first")
        R.mark_loaded("workspace", "skill:excel-helper")
        row = self.conn.execute("SELECT client, cwd FROM session WHERE sid='workspace'").fetchone()
        self.assertEqual(tuple(row), ("test-host", "D:/first"))
        result = R.route("add a totals row", sid="workspace", cwd="D:/second")
        self.assertEqual(result["context_mode"], "new_task")
        self.assertFalse(result["sticky"])
        self.assertNotEqual(hook._sid({"cwd": "D:/same"}), hook._sid({"cwd": "D:/same"}))

    def test_legacy_unverified_active_is_not_inherited(self):
        indexer.build(self.conn, self.cfg, force=True)
        session.save(self.conn, "legacy", "cli", "", {
            "turn": 3, "active": {"skill:excel-helper": {"score": 0.99}},
        })
        R = router.Router(self.cfg, self.conn)
        d = R.route("add a totals row", sid="legacy")
        self.assertFalse(d["sticky"])
        self.assertFalse(session.load(self.conn, "legacy")["active"])
        self.assertFalse(R.mark_loaded("legacy", "skill:not-installed"))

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

    def test_repeat_unloaded_prompt_remains_actionable(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        prompt = "convert this csv into a table"
        self.assertTrue(R.route(prompt, sid="repeat")["inject"])
        again = R.route(prompt, sid="repeat")
        self.assertTrue(again["inject"])
        self.assertFalse(again["sticky"])

    def test_feedback_invalidates_candidate_cache(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        prompt = "convert this csv into a table"
        before = R._candidates(prompt)[0]["score"]
        R.nope("skill:excel-helper")
        after = R._candidates(prompt)[0]["score"]
        self.assertLess(after, before)

    def test_stale_active_is_not_reminded(self):
        c = {"id": "skill:excel-helper", "name": "excel-helper", "score": 0.0}
        state = {"turn": 9, "active": {c["id"]: {"used": 1, "turns": 1}}}
        for _ in range(3):
            decision = policy.decide([c], state, self.cfg, "unrelated")
            self.assertEqual(decision["context"], "")
            state = {"turn": decision["turn"], "active": decision["active"]}
        self.assertFalse(decision["active"])

    @unittest.skipUnless(paths.IS_WIN, "Windows wrapper")
    def test_generated_wrapper_uses_utf8(self):
        from skr import adapters
        adapters.write_wrappers()
        for name, sub in (("skr-hook-claude", "hook claude"), ("skr-hook-codex", "hook codex"),
                          ("skr-hook-openbitfun", "hook openbitfun")):
            wrapper = paths.bin_dir() / (name + ".cmd")
            text = wrapper.read_text(encoding="utf-8")
            self.assertIn("-X utf8", text)
            self.assertIn(sub, text)
            self.assertNotIn(b"\r\r\n", wrapper.read_bytes())

    def test_codex_hook_install_trust_and_uninstall(self):
        from skr import adapters

        # Codex 0.180 对既有 hooks.json 中 matcher=Bash、command="rtk hook codex" 的声明哈希。
        self.assertEqual(
            adapters._codex_trust_hash("pre_tool_use", "Bash", {"type": "command", "command": "rtk hook codex"}),
            "sha256:be6c6fcb2978ea348dd05101efed0afcf00efcbfb5d7e78949108142c875a77d",
        )
        old_codex_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.home / ".codex")

        def restore_codex_home():
            if old_codex_home is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_codex_home

        self.addCleanup(restore_codex_home)
        codex_dir = self.home / ".codex"
        codex_dir.mkdir()
        hooks_p = codex_dir / "hooks.json"
        config_p = codex_dir / "config.toml"
        existing_hooks = {
            "description": "keep",
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "echo session", "timeout": 15}],
                                  "matcher": "startup|resume|clear|compact"}],
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo prompt", "timeout": 15}]}],
                "PostToolUse": [{"hooks": [{"type": "command", "command": "echo post", "timeout": 60}],
                                 "matcher": "*"}],
            },
        }
        hooks_p.write_text(json.dumps(existing_hooks), encoding="utf-8")
        existing_sections = "\n".join(
            f"[hooks.state.'{hooks_p}:{label}:0:0']\ntrusted_hash = \"sha256:keep-{label}\""
            for label in ("session_start", "user_prompt_submit", "post_tool_use")
        )
        config_p.write_text(
            "[hooks.state]\n\n" + existing_sections + "\n\n[mcp_servers.demo]\nurl = \"http://127.0.0.1:1/mcp\"\n",
            encoding="utf-8",
        )

        res = adapters.install_codex()
        self.assertEqual(set(res["installed"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        self.assertEqual(len(res["trusted"]), 3)
        data = json.loads(hooks_p.read_text(encoding="utf-8"))
        self.assertEqual(data["description"], "keep")
        for event, sub in (("SessionStart", "session-start"), ("UserPromptSubmit", "user-prompt"),
                           ("PostToolUse", "post-tool")):
            groups = data["hooks"][event]
            self.assertEqual(len(groups), 2)
            self.assertEqual(groups[0], existing_hooks["hooks"][event][0])
            command = groups[1]["hooks"][0]["command"]
            self.assertIn("skr-hook-codex", command)
            self.assertIn(sub, command)

        cfg_text = config_p.read_text(encoding="utf-8")
        for label in ("session_start", "user_prompt_submit", "post_tool_use"):
            self.assertIn(f'trusted_hash = "sha256:keep-{label}"', cfg_text)
        parsed = tomllib.loads(cfg_text)
        state = parsed["hooks"]["state"]
        for label in ("session_start", "user_prompt_submit", "post_tool_use"):
            key = f"{hooks_p}:{label}:1:0"
            self.assertIn(key, state)
            self.assertTrue(state[key]["trusted_hash"].startswith("sha256:"))
        self.assertIn("[mcp_servers.demo]", cfg_text)
        status = adapters.codex_hook_status()
        self.assertTrue(status["trusted"])
        self.assertEqual(set(status["events"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        self.assertTrue(status["wrapper_exists"])

        adapters.install_codex()
        data2 = json.loads(hooks_p.read_text(encoding="utf-8"))
        for event in ("SessionStart", "UserPromptSubmit", "PostToolUse"):
            self.assertEqual(len(data2["hooks"][event]), 2)
        self.assertTrue(adapters.codex_hook_status()["trusted"])

        un = adapters.uninstall_codex()
        self.assertEqual(set(un["removed"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        self.assertEqual(len(un["removed_trust"]), 3)
        after = json.loads(hooks_p.read_text(encoding="utf-8"))
        for event in ("SessionStart", "UserPromptSubmit", "PostToolUse"):
            self.assertEqual(after["hooks"][event], existing_hooks["hooks"][event])
        after_state = tomllib.loads(config_p.read_text(encoding="utf-8"))["hooks"]["state"]
        for label in ("session_start", "user_prompt_submit", "post_tool_use"):
            self.assertEqual(after_state[f"{hooks_p}:{label}:0:0"]["trusted_hash"], f"sha256:keep-{label}")
        self.assertFalse(any("skr-hook-codex" in key for key in after_state))
        self.assertEqual(adapters.codex_hook_status()["events"], [])

    def test_codex_install_refuses_broken_hooks_json(self):
        from skr import adapters

        old_codex_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.home / ".codex")

        def restore_codex_home():
            if old_codex_home is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_codex_home

        self.addCleanup(restore_codex_home)
        codex_dir = self.home / ".codex"
        codex_dir.mkdir()
        hooks_p = codex_dir / "hooks.json"
        hooks_p.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            adapters.install_codex()
        self.assertEqual(hooks_p.read_text(encoding="utf-8"), "{broken")
        self.assertFalse((codex_dir / "config.toml").exists())

    def test_codex_bash_read_marks_skill_loaded(self):
        import threading
        from types import SimpleNamespace
        from skr import hook

        indexer.build(self.conn, self.cfg, force=True)
        st = SimpleNamespace(router=router.Router(self.cfg, self.conn), conn=self.conn,
                             cfg=self.cfg, lock=threading.RLock())
        base = {"session_id": "codex-bash", "cwd": str(self.skills), "client": "codex"}
        first = hook.handle_payload(
            {**base, "hook_event_name": "UserPromptSubmit", "prompt": "convert this csv into a table"},
            state=st,
        )
        self.assertIn("excel-helper", first["hookSpecificOutput"]["additionalContext"])
        row = self.conn.execute("SELECT client FROM session WHERE sid='codex-bash'").fetchone()
        self.assertEqual(row["client"], "codex")

        skill_path = self.skills / "excel-helper" / "SKILL.md"
        hook.handle_payload({
            **base, "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": f'Get-Content -Raw "{skill_path}" | Select-Object -First 200'},
        }, state=st)
        self.assertIn("skill:excel-helper", session.load(self.conn, "codex-bash")["active"])

        neg = {"session_id": "codex-bash-neg", "cwd": str(self.skills), "client": "codex"}
        hook.handle_payload(
            {**neg, "hook_event_name": "UserPromptSubmit", "prompt": "convert this csv into a table"},
            state=st,
        )
        for command in (
            f'Get-ChildItem "{skill_path.parent}"',
            f'Test-Path "{skill_path}"',
            f'Set-Content -Path "{skill_path}" -Value "x"',
        ):
            hook.handle_payload({
                **neg, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": command},
            }, state=st)
        self.assertEqual(session.load(self.conn, "codex-bash-neg")["active"], {})

    def test_codex_hook_cli_maps_client(self):
        from unittest import mock
        from skr import cli, hook

        args = type("Args", (), {"event": "codex", "target": "user-prompt"})()
        with mock.patch.object(hook, "run_cli", return_value=0) as run:
            self.assertEqual(cli.cmd_hook(args), 0)
            run.assert_called_once_with("UserPromptSubmit", client="codex")
        args = type("Args", (), {"event": "claude", "target": "post-tool"})()
        with mock.patch.object(hook, "run_cli", return_value=0) as run:
            self.assertEqual(cli.cmd_hook(args), 0)
            run.assert_called_once_with("PostToolUse", client="claude-code")


    def _use_openbitfun_config(self):
        old = os.environ.get("OPENBITFUN_CONFIG_DIR")
        cfg_dir = self.home / "openbitfun-config"
        cfg_dir.mkdir()
        os.environ["OPENBITFUN_CONFIG_DIR"] = str(cfg_dir)

        def restore():
            if old is None:
                os.environ.pop("OPENBITFUN_CONFIG_DIR", None)
            else:
                os.environ["OPENBITFUN_CONFIG_DIR"] = old

        self.addCleanup(restore)
        return cfg_dir

    def test_openbitfun_hook_install_upgrades_legacy_and_uninstall(self):
        from skr import adapters
        cfg_dir = self._use_openbitfun_config()
        hooks_p = cfg_dir / "hooks.json"
        existing = {
            "description": "keep",
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": "echo prompt"}]},
                    {"hooks": [{"type": "command", "command": '"C:\\old\\skr-hook-claude.cmd" user-prompt'}]},
                ],
                "PostToolUse": [
                    {"hooks": [{"type": "command", "command": "echo post"}]},
                ],
            },
        }
        hooks_p.write_text(json.dumps(existing), encoding="utf-8")

        res = adapters.install_openbitfun()
        self.assertEqual(set(res["installed"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        data = json.loads(hooks_p.read_text(encoding="utf-8"))
        self.assertEqual(data["description"], "keep")
        prompt_groups = data["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(prompt_groups), 2)
        self.assertEqual(prompt_groups[0], existing["hooks"]["UserPromptSubmit"][0])
        self.assertIn("skr-hook-openbitfun", prompt_groups[1]["hooks"][0]["command"])
        self.assertNotIn("skr-hook-claude", json.dumps(prompt_groups))
        self.assertEqual(len(data["hooks"]["PostToolUse"]), 2)
        self.assertEqual(data["hooks"]["PostToolUse"][0], existing["hooks"]["PostToolUse"][0])
        status = adapters.openbitfun_hook_status()
        self.assertEqual(set(status["events"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        self.assertTrue(status["wrapper_exists"])
        self.assertFalse(status["legacy_claude_wrapper"])

        adapters.install_openbitfun()
        data2 = json.loads(hooks_p.read_text(encoding="utf-8"))
        self.assertEqual(len(data2["hooks"]["UserPromptSubmit"]), 2)
        self.assertEqual(len(data2["hooks"]["PostToolUse"]), 2)

        un = adapters.uninstall_openbitfun()
        self.assertEqual(set(un["removed"]), {"SessionStart", "UserPromptSubmit", "PostToolUse"})
        after = json.loads(hooks_p.read_text(encoding="utf-8"))
        self.assertEqual(after["hooks"]["UserPromptSubmit"], existing["hooks"]["UserPromptSubmit"][:1])
        self.assertEqual(after["hooks"]["PostToolUse"], existing["hooks"]["PostToolUse"])
        self.assertNotIn("SessionStart", after["hooks"])
        self.assertEqual(adapters.openbitfun_hook_status()["events"], [])

    def test_openbitfun_install_refuses_broken_hooks_json(self):
        from skr import adapters
        cfg_dir = self._use_openbitfun_config()
        hooks_p = cfg_dir / "hooks.json"
        hooks_p.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            adapters.install_openbitfun()
        self.assertEqual(hooks_p.read_text(encoding="utf-8"), "{broken")

    def test_openbitfun_execcommand_read_marks_skill_loaded(self):
        import threading
        from types import SimpleNamespace
        from skr import hook

        indexer.build(self.conn, self.cfg, force=True)
        st = SimpleNamespace(router=router.Router(self.cfg, self.conn), conn=self.conn,
                             cfg=self.cfg, lock=threading.RLock())
        base = {"session_id": "openbitfun-exec", "cwd": str(self.skills), "client": "openbitfun"}
        first = hook.handle_payload(
            {**base, "hook_event_name": "UserPromptSubmit", "prompt": "convert this csv into a table"},
            state=st,
        )
        self.assertIn("excel-helper", first["hookSpecificOutput"]["additionalContext"])
        row = self.conn.execute("SELECT client FROM session WHERE sid='openbitfun-exec'").fetchone()
        self.assertEqual(row["client"], "openbitfun")
        skill_path = self.skills / "excel-helper" / "SKILL.md"
        hook.handle_payload({
            **base, "hook_event_name": "PostToolUse", "tool_name": "ExecCommand",
            "tool_input": {"cmd": f'Get-Content -Raw "{skill_path}"'},
        }, state=st)
        self.assertIn("skill:excel-helper", session.load(self.conn, "openbitfun-exec")["active"])

    def test_openbitfun_read_marks_skill_loaded(self):
        import threading
        from types import SimpleNamespace
        from skr import hook

        indexer.build(self.conn, self.cfg, force=True)
        st = SimpleNamespace(router=router.Router(self.cfg, self.conn), conn=self.conn,
                             cfg=self.cfg, lock=threading.RLock())
        base = {"session_id": "openbitfun-read", "cwd": str(self.skills), "client": "openbitfun"}
        first = hook.handle_payload(
            {**base, "hook_event_name": "UserPromptSubmit", "prompt": "convert this csv into a table"},
            state=st,
        )
        self.assertIn("必须先用 Read", first["hookSpecificOutput"]["additionalContext"])
        skill_path = self.skills / "excel-helper" / "SKILL.md"
        hook.handle_payload({
            **base, "hook_event_name": "PostToolUse", "tool_name": "Read",
            "tool_input": {"file_path": str(skill_path)},
        }, state=st)
        loaded = session.load(self.conn, "openbitfun-read")
        self.assertIn("skill:excel-helper", loaded["active"])
        self.assertNotIn("skill:excel-helper", loaded["pending"])

    def test_openbitfun_hook_cli_maps_client(self):
        from unittest import mock
        from skr import cli, hook

        args = type("Args", (), {"event": "openbitfun", "target": "user-prompt"})()
        with mock.patch.object(hook, "run_cli", return_value=0) as run:
            self.assertEqual(cli.cmd_hook(args), 0)
            run.assert_called_once_with("UserPromptSubmit", client="openbitfun")

    def test_hook_statuses_share_one_schema(self):
        from skr import adapters

        statuses = adapters.hook_statuses()
        self.assertEqual(set(statuses), {"claude-code", "codex", "openbitfun"})
        required = {
            "client", "hooks", "config", "config_exists", "events",
            "installed", "wrapper_exists", "trusted", "needs_upgrade",
            "healthy", "issues",
        }
        for client, item in statuses.items():
            self.assertEqual(item["client"], client)
            self.assertTrue(required <= set(item))
            self.assertIsInstance(item["events"], list)
            self.assertIsInstance(item["issues"], list)
        cfg = config.load()
        self.assertIn("openbitfun", cfg["core"]["clients"])
        self.assertIn("openbitfun", cfg["clients"])

    def test_refresh_index_does_not_hold_request_lock(self):
        import threading
        from unittest import mock
        from skr import daemon

        state = daemon.State(self.cfg)
        started = threading.Event()
        release = threading.Event()
        seen = {}

        def fake_build(conn, cfg):
            seen["conn"] = conn
            started.set()
            release.wait(2)
            return {"changed": False, "generation": 1}

        try:
            with mock.patch.object(daemon.indexer, "build", side_effect=fake_build):
                worker = threading.Thread(target=daemon.refresh_index, args=(state,))
                worker.start()
                self.assertTrue(started.wait(1))
                acquired = state.lock.acquire(blocking=False)
                self.assertTrue(acquired)
                if acquired:
                    state.lock.release()
                release.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
            self.assertNotEqual(seen["conn"], state.conn)
            with self.assertRaises(Exception):
                seen["conn"].execute("SELECT 1")
        finally:
            state.conn.close()

    def test_spec_skill_does_not_inject_build_skill(self):
        spec = self.skills / "modulator-spec" / "SKILL.md"
        spec.parent.mkdir()
        spec.write_text(
            "---\nname: modulator-spec\ndescription: Write a spec.md with requirements and acceptance commands.\n---\n"
            "## 适用范围\n适用于写规格、需求分析、验收标准。", encoding="utf-8"
        )
        build = self.skills / "modulator-build" / "SKILL.md"
        build.parent.mkdir()
        build.write_text(
            "---\nname: modulator-build\ndescription: Implement a feature against a spec.md and run verification commands.\n---\n"
            "## 适用范围\n适用于按规格实现、构建、验证。", encoding="utf-8"
        )
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        spec_prompt = "按这个需求写一份完整的 spec 规格文档，包含验收命令"
        spec = R.route(spec_prompt, sid="spec-only")
        spec_names = [c["name"] for c in spec["inject"] + spec["hint"]]
        self.assertIn("modulator-spec", spec_names)
        self.assertNotIn("modulator-build", spec_names)
        build_prompt = "按 spec 实现功能，改完跑验证命令"
        build = R.route(build_prompt, sid="build-only")
        build_names = [c["name"] for c in build["inject"] + build["hint"]]
        self.assertIn("modulator-build", build_names)
        self.assertNotIn("modulator-spec", build_names)

    def test_scope_contract_is_extracted_and_token_bounded(self):
        path = self.skills / "recording-converter" / "SKILL.md"
        path.parent.mkdir()
        path.write_text(
            "---\nname: recording-converter\ndescription: 把 HAR capture 录制转成 Postman collection\n---\n"
            "开发项目 shortcut postman collection", encoding="utf-8"
        )
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        for prompt in (
            "recording-converter chart Postman collection",
            "recording-converter HAR Postman 这个路由不对，继续修复",
        ):
            decision = R.route(prompt, sid=prompt)
            self.assertNotIn("recording-converter", [c["name"] for c in decision["inject"] + decision["hint"]])
        positive = R.route("Convert HAR into Postman collection", sid="converter")
        self.assertIn("recording-converter", [c["name"] for c in positive["inject"] + positive["hint"]])

    def test_renamed_full_body_scope_and_runtime_separation(self):
        from skr import scope
        body = "\n".join(f"## Background {i}\nOrdinary implementation examples." for i in range(15))
        body += "\n## 适用范围\n适用于 CedarCloud / Maple 平台的接口断言修复。\n"
        body += "## 前置要求\n需要 cookie、Python 和网络连接。\n"
        body += "## 输入\n| 类型 | 说明 |\n| 本地执行历史 JSON | 离线输入 |\n"
        contract = scope.extract("修复数据库返回顺序引起的断言失败。", body)
        self.assertIsNotNone(scope.check(contract, "修复 Python 项目的分页断言失败")[0])
        self.assertIsNone(scope.check(contract, "CedarCloud 接口断言行序错位，请修复")[0])
        self.assertIsNone(scope.check(contract, "本地执行历史 JSON 的断言失败，请修复")[0])
        self.assertTrue(any(e["line"] > 25 for e in contract["evidence"]))
        self.assertTrue(any(e["role"] == "runtime" for e in contract["evidence"]))
        domain = next(r for r in contract["requirements"] if r["kind"] == "domain")
        self.assertNotIn("本地执行历史 JSON", domain["any"])
        self.assertIn("本地执行历史 JSON", contract["offline_inputs"])
        self.assertIsNotNone(scope.check(contract, "Python cookie 网络连接和分页测试")[0])
        multi = scope.extract("修复断言串行故障。", "## 适用范围\n适用于 CedarCloud / Maple 平台。\n"
                              "## 输入\n| 类型 | 说明 |\n|---|---|\n| 本地执行历史 JSON | 离线输入 |\n")
        self.assertIsNone(scope.check(multi, "本地执行历史 JSON 的断言串行，请修复")[0])
        self.assertIsNotNone(scope.check(multi, "只有执行历史名称，没有平台")[0])
        nested = scope.extract("修复断言串行故障。", "## Not covered\n### Exclusion scope\n"
                               "Use when data mismatch happens.\n")
        self.assertFalse(any(e["role"] == "positive" and e["line"] > 0 for e in nested["evidence"]))
        self.assertIsNone(scope.check(nested, "修复断言串行故障，数据不匹配")[0])

    def test_renamed_converter_requires_both_ends(self):
        from skr import scope
        contract = scope.extract("把 TRACE 录制转换成 DeltaPack 文件。", "## Steps\n开发项目 regression tests")
        self.assertIsNotNone(scope.check(contract, "开发一个页面并输出 DeltaPack 文件")[0])
        self.assertIsNone(scope.check(contract, "把 TRACE 录制转换成 DeltaPack")[0])
        self.assertFalse(scope.contains("chart", "har"))
        self.assertFalse(scope.contains("MapleTree", "Maple"))

    def test_renamed_platform_positive_negative_routes(self):
        for name in ("cedar-fixer", "renamed-utility"):
            folder = self.skills / name
            folder.mkdir()
            (folder / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: 修复接口执行历史中的断言串行与行序错位。\n---\n"
                "## 适用范围\n适用于 CedarCloud / Maple 平台的接口断言修复。\n"
                "## 前置要求\n需要 cookie 凭据和 Python。\n", encoding="utf-8"
            )
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        for prompt, expected in (
            ("CedarCloud 执行历史断言串行，修复接口行序错位", True),
            ("Python 测试断言串行，修复行序错位", False),
            ("CedarCloud 执行历史断言串行，但不要修复，只解释", True),
        ):
            result = R.route(prompt, sid=prompt)
            shown = {c["name"] for c in result["inject"] + result["hint"]}
            self.assertEqual({"cedar-fixer", "renamed-utility"} <= shown, expected)

    def test_english_prototype_recalled_for_chinese_without_name(self):
        folder = self.skills / "saffron"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            "---\nname: saffron\ndescription: Use when asked for a prototype worth keeping. Runs from brief to a finished prototype.\n---\n"
            "## Requirements\nNode 22 and screenshot checks\n## Modes\nOther skills: saffron-judge saffron-report",
            encoding="utf-8"
        )
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        prompt = "开发一个值得保留的 Three.js 海边动画原型，做成可运行网页"
        plain = R.route("开发一个 Three.js 海边动画原型，做成可运行网页", sid="plain-prototype")
        self.assertNotIn("saffron", [c["name"] for c in plain["inject"] + plain["hint"]])
        first = R.route(prompt, sid="renamed-prototype")
        self.assertIn("saffron", [c["name"] for c in first["inject"] + first["hint"]])
        self.assertEqual(session.load(self.conn, "renamed-prototype")["task_anchor"], prompt)
        R.mark_loaded("renamed-prototype", "skill:saffron")
        second = R.route("修复下，改为日出的背景", sid="renamed-prototype")
        self.assertEqual(second["context_mode"], "followup")
        self.assertIn("saffron", [c["name"] for c in second["sticky"]])
        unrelated = R.route("解释一下 Three.js 的渲染管线", sid="explanation")
        self.assertNotIn("saffron", [c["name"] for c in unrelated["inject"] + unrelated["hint"]])

    def test_excluded_scope_does_not_reject_shared_generic_concepts(self):
        from skr import scope
        contract = scope.extract("修复断言串行故障", "## 何时使用\n- Do NOT use when：真实数据不匹配，期望值与实际值集合不同。\n")
        self.assertIsNone(scope.check(contract, "修复断言失败，同一组值顺序置换")[0])
        self.assertEqual(scope.check(contract, "断言串行，真实数据不匹配，期望值与实际值集合不同")[0], "excluded_scope")

    def test_negated_required_action_and_routing_discussion(self):
        from skr import scope
        contract = scope.extract("按执行历史批量停用接口并推送上线。", "")
        self.assertIsNone(scope.check(contract, "根据执行历史停用接口并推送")[0])
        self.assertIsNotNone(scope.check(contract, "执行历史只查看，不停用也不推送")[0])
        self.assertEqual(scope.check(contract, "这个路由不对，执行历史停用推送是另一个任务")[0], "routing_feedback")

    def test_scope_sections_do_not_leak_examples_or_other_skill_references(self):
        from skr import scope
        contract = scope.extract("Build web prototypes.", "## Scope\nCreate a working page.\n"
                                 "## Examples\nYonAPI postman serial-assert-fix\n"
                                 "```\n适用于 BogusPlatform\n```\n"
                                 "## Not covered\nDatabase repair belongs to another skill.\n")
        self.assertNotIn("YonAPI", contract["positive"])
        self.assertNotIn("BogusPlatform", contract["positive"])
        self.assertNotIn("Database repair", contract["positive"])
        self.assertFalse(contract["requirements"])
        self.assertTrue(any(e["role"] == "negative" and "Database repair" in e["text"] for e in contract["evidence"]))

    def test_conversion_languages_and_unrelated_negative_constraints(self):
        from skr import scope
        for description in ("将 TRACE 录制转为 DeltaPack 文件。", "Convert TRACE recordings into DeltaPack files."):
            contract = scope.extract(description, "## Requirements\nUse cookie and Python\n")
            for prompt, allowed in (("Convert TRACE recording into DeltaPack", True),
                                    ("开发一个页面并输出 DeltaPack", False),
                                    ("只有 TRACE 录制，没有输出格式", False)):
                self.assertEqual(scope.check(contract, prompt)[0] is None, allowed, (description, prompt))
            self.assertFalse(any("cookie" in r["any"] for r in contract["requirements"]))
        contract = scope.extract("按执行历史批量停用接口并推送上线。", "")
        self.assertIsNone(scope.check(contract, "执行历史停用接口并推送，不要跳过快照，也不要修改源文件")[0])

    def test_explicit_command_selects_requested_skill(self):
        indexer.build(self.conn, self.cfg, force=True)
        R = router.Router(self.cfg, self.conn)
        result = R.route("Use /excel-helper to edit Excel tables and write conventional commit messages", sid="explicit")
        self.assertEqual([c["name"] for c in result["inject"] + result["hint"]], ["excel-helper"])

    def test_script_transform_intent_requires_action_and_script_object(self):
        from skr import scope
        for text in (
            "友云测（YonTest）后置JS脚本改写助手。",
            "Rewrite the YonTest post-script to filter syntax.",
            "YonTest 用例的后置 JS 脚本用数组索引取值会因为行顺序不稳定而失败，帮我改写成 filter 语法",
            "YonAPI 执行历史 execHistoryId=123 的后置脚本断言串行，同一组期望值顺序置换，帮我按差异值修复断言",
            "改写 YonTest 后置 JS 脚本的 getPathObj 数组索引为 filter 语法，并模拟运行断言",
        ):
            self.assertIn("script_transform", scope.concepts(text), text)
        for text in (
            "YonAPI 执行历史的后置断言失败是真实数据不匹配，期望值与实际值集合不同",
            "YonAPI 执行历史的后置脚本断言失败，期望值与实际值集合不同，属于真实数据不匹配",
            "修复 tests/test_core.py 中失败的分页断言，原因是数据库返回行顺序变化导致期望值和实际值不一致",
            "分析 YonTest 后置断言失败原因，只读排查",
        ):
            self.assertNotIn("script_transform", scope.concepts(text), text)
        contract = scope.extract(
            "友云测（YonTest）后置JS脚本改写助手。当用户需要改写 YonTest 后置脚本（数组索引 → filter）时使用。", ""
        )
        self.assertEqual(
            scope.check(contract, "YonAPI 执行历史的后置断言失败是真实数据不匹配，期望值与实际值集合不同")[0],
            "missing_required_scope",
        )
        self.assertIsNone(scope.check(contract, "帮我改写 YonTest 后置脚本，把数组索引转成 filter 语法")[0])

    def test_delivery_action_needed_for_single_concept(self):
        from skr import scope
        self.assertTrue(scope.extract("Use when asked for a prototype worth keeping.", "")["creates_deliverable"])
        self.assertTrue(scope.extract("Design an interactive canvas.", "")["creates_deliverable"])
        self.assertFalse(scope.extract("Extract markdown content from web pages.", "")["creates_deliverable"])
        self.assertFalse(scope.extract("Brand voice and visual identity.", "")["creates_deliverable"])
        self.assertFalse(scope.extract("Design guidelines for prototypes.", "")["creates_deliverable"])
        self.assertFalse(scope.extract("Repair existing prototypes.", "")["creates_deliverable"])

    def test_chinese_development_concepts(self):
        from skr import scope
        found = scope.concepts("开发一个智能体，实现功能，修复 bug，补测试，做计划和需求分析及架构设计")
        self.assertTrue({"build", "agent", "repair", "test", "plan", "requirements", "architecture"} <= found)
        self.assertTrue(scope.invoked("100x 帮我做一个咖啡店网页原型", "100x"))
        self.assertTrue(scope.invoked("用100x做原型", "100x"))
        self.assertFalse(scope.invoked("Use /100x-status to check this run", "100x"))
        self.assertTrue(scope.invoked("Use /100x-status to check this run", "100x-status"))

    def test_prototype_keep_scope_gate(self):
        from skr import scope
        contract = scope.extract(
            "Use when the owner types 100x, with or without a brief, or asks for a prototype worth keeping. "
            "Runs one thread from brief to a finished prototype.",
            "",
            "100x",
        )
        self.assertIn("prototype_keep", contract["primary"])
        self.assertIn(("intent", "prototype_keep"), [(r["kind"], r.get("concept")) for r in contract["requirements"]])
        self.assertEqual(scope.check(contract, "开发一个 Three.js 海边动画原型，做成可运行网页")[0], "missing_required_scope")
        for prompt in (
            "开发一个值得保留的可运行网页原型，包含海边动画和太阳场景",
            "做一个新原型，做一个咖啡店网页",
            "100x 帮我做一个咖啡店网页原型",
        ):
            self.assertIsNone(scope.check(contract, prompt)[0], prompt)
        self.assertEqual(
            scope.check(contract, "100x 仅在显式 100x 或可保留原型/新原型时进入，不要自动显示触发")[0],
            "routing_feedback",
        )

    def test_scope_coding_intent_and_name_requirements(self):
        from skr import scope
        ponytail = scope.extract(
            "Lazy senior dev mode: the smallest change. Use on any coding task (writing, fixing, refactoring, reviewing).", ""
        )
        self.assertTrue(ponytail["broad_coding"])
        self.assertEqual(ponytail["primary"], ["modify", "simplify"])
        self.assertTrue(scope.extract("Read this index before a non-trivial task.", "")["broad_coding"])
        self.assertNotIn("diagram", scope.concepts("Design the system architecture for a service."))
        self.assertIn("diagram", scope.concepts("Draw the architecture diagram for the service."))
        for name, intent in (("ponytail-review", "review"), ("ponytail-audit", "audit"), ("planning", "plan")):
            contract = scope.extract("Quality review of a change. Use for review this.", "", name)
            self.assertIn(("intent", intent), [(r["kind"], r.get("concept")) for r in contract["requirements"]])
        self.assertIn("coding_task", scope.concepts("帮我重构一下这段代码，精简重复逻辑，保持原有功能不变"))
        self.assertIn("simplify", scope.concepts("修改 pcagent 的干预动作代码，减少重复实现，改完做自验证"))

    def test_scope_snapshot_migrates_and_preserves_session(self):
        indexer.build(self.conn, self.cfg, force=True)
        session.save(self.conn, "survives", "cli", "", {"task_anchor": "table"})
        self.conn.execute("DROP TABLE scope_contract")
        self.conn.execute("DELETE FROM meta WHERE k='index_version'")
        self.conn.commit()
        indexer.build(self.conn, self.cfg)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM scope_contract").fetchone()[0], 3)
        self.assertEqual(session.load(self.conn, "survives")["task_anchor"], "table")

    def test_legacy_llm_status_and_doctor_fix(self):
        import contextlib
        import io
        from skr import cli

        p = paths.config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "# keep comment\n"
            "[core]\nport = 47821\n\n"
            "[route]\n"
            'llm_endpoint = "http://127.0.0.1:9999/v1"\n'
            'llm_model = "test-model"\n'
            "llm_timeout_ms = 5000\n"
            "hint_threshold = 0.6\n\n"
            "[llm]\n"
            'api = "openai"\n',
            encoding="utf-8",
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["status", "--json"]), 0)
        status = json.loads(buf.getvalue())
        self.assertIn("route.llm_endpoint", status["llm_legacy_keys"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["doctor", "--fix", "--json"])
        self.assertIn(rc, (0, 1))
        doctor = json.loads(buf.getvalue())
        self.assertIn("route.llm_endpoint", doctor["fixed"])
        self.assertEqual(doctor["llm_legacy_keys"], [])

        raw = tomllib.loads(p.read_text(encoding="utf-8"))
        self.assertNotIn("llm_endpoint", raw["route"])
        self.assertEqual(raw["route"]["hint_threshold"], 0.6)
        self.assertEqual(raw["llm"]["endpoint"], "http://127.0.0.1:9999/v1")
        self.assertEqual(raw["llm"]["model"], "test-model")
        self.assertEqual(raw["llm"]["timeout_ms"], 5000)
        self.assertEqual(raw["llm"]["api"], "openai")
        self.assertEqual(raw["llm"]["mode"], "custom")
        self.assertIn("# keep comment", p.read_text(encoding="utf-8"))
        self.assertEqual(config.migrate_legacy_llm()["migrated"], [])

    def test_legacy_llm_migration_appends_llm_section(self):
        p = paths.config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "[route]\n"
            'llm_endpoint = "http://127.0.0.1:9999/v1"\n'
            'llm_model = ""\n'
            "llm_timeout_ms = 3000\n"
            "rerank = \"off\"\n",
            encoding="utf-8",
        )
        res = config.migrate_legacy_llm()
        self.assertEqual(set(res["migrated"]), {"route.llm_endpoint", "route.llm_model", "route.llm_timeout_ms"})
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(raw["route"]["rerank"], "off")
        self.assertNotIn("llm_endpoint", raw["route"])
        self.assertEqual(raw["llm"]["mode"], "custom")
        self.assertEqual(raw["llm"]["endpoint"], "http://127.0.0.1:9999/v1")
        self.assertEqual(raw["llm"]["timeout_ms"], 3000)
        self.assertNotIn("model", raw["llm"])

    def test_refresh_force_rebuild_verifies_generation(self):
        import contextlib
        import io
        from skr import cli

        indexer.build(self.conn, self.cfg, force=True)
        before = db.generation(self.conn)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["refresh", "--json", "--no-mcp"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["before"], before)
        self.assertGreater(out["after"], before)
        self.assertEqual(out["skills"], 3)
        self.assertEqual(out["total"], 3)
        backup = paths.db_path().with_name(paths.db_path().name + ".refresh-bak")
        self.assertFalse(backup.exists())
        conn = db.connect()
        try:
            self.assertEqual(db.generation(conn), out["after"])
        finally:
            conn.close()

    def test_refresh_restores_backup_on_invalid_result(self):
        import contextlib
        import io
        from unittest import mock
        from skr import cli

        indexer.build(self.conn, self.cfg, force=True)
        before = db.generation(self.conn)

        def bad_build(conn, cfg, **kwargs):
            conn.execute("UPDATE meta SET v='999' WHERE k='generation'")
            conn.execute("UPDATE capability SET enabled=0")
            conn.commit()
            return {
                "changed": True,
                "generation": 999,
                "skills": 0,
                "mcp_tools": 0,
                "changed_cards": 1,
                "total": 0,
            }

        buf = io.StringIO()
        with mock.patch.object(indexer, "build", side_effect=bad_build):
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["refresh", "--json", "--no-mcp"])
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertTrue(out["restored"])
        self.assertIn("index is empty", out["error"])
        conn = db.connect()
        try:
            self.assertEqual(db.generation(conn), before)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM capability WHERE enabled=1").fetchone()[0],
                3,
            )
        finally:
            conn.close()

    def test_refresh_restores_backup_when_mcp_tools_drop_to_zero(self):
        import contextlib
        import io
        from unittest import mock
        from skr import cli

        indexer.build(self.conn, self.cfg, force=True)
        self.conn.execute("UPDATE capability SET kind='mcp_tool' WHERE id='skill:excel-helper'")
        self.conn.commit()
        before = db.generation(self.conn)

        def drop_mcp(conn, cfg, **kwargs):
            conn.execute("UPDATE capability SET enabled=0 WHERE kind='mcp_tool'")
            conn.execute("UPDATE meta SET v='999' WHERE k='generation'")
            conn.commit()
            return {
                "changed": True,
                "generation": 999,
                "skills": 3,
                "mcp_tools": 0,
                "changed_cards": 1,
                "total": 2,
            }

        buf = io.StringIO()
        with mock.patch.object(indexer, "build", side_effect=drop_mcp):
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["refresh", "--json"])
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertTrue(out["restored"])
        self.assertIn("MCP tools dropped to zero", out["error"])
        conn = db.connect()
        try:
            self.assertEqual(db.generation(conn), before)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM capability WHERE kind='mcp_tool' AND enabled=1"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_scan_mcp_keeps_cached_tools_on_probe_failure(self):
        from unittest import mock

        old = [{"name": "old_tool", "description": "Keep me."}]
        cache = {"demo-key": {"tools": old, "ok": True, "updated": 0}}
        servers = {"demo": {"key": "demo-key", "command": "demo"}}
        with mock.patch.object(scan, "load_mcp_servers", return_value=servers):
            with mock.patch.object(scan, "probe_mcp_server", return_value=(False, [])):
                cards = scan.scan_mcp([], timeout=0.01, cache=cache)
        self.assertEqual([c.name for c in cards], ["demo:old_tool"])
        self.assertFalse(cache["demo-key"]["ok"])
        self.assertEqual(cache["demo-key"]["tools"], old)

    def test_status_reports_mcp_cache_fallback(self):
        import contextlib
        import io
        from skr import cli

        self.conn.execute(
            "INSERT OR REPLACE INTO mcp_cache(server, tools, ok, updated) VALUES(?,?,?,?)",
            ("a.json::demo", json.dumps([{"name": "old_tool"}]), 0, 0),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO mcp_cache(server, tools, ok, updated) VALUES(?,?,?,?)",
            ("a.json::healthy", json.dumps([{"name": "live_tool"}]), 1, 0),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO mcp_cache(server, tools, ok, updated) VALUES(?,?,?,?)",
            ("a.json::failed", "[]", 0, 0),
        )
        self.conn.commit()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["status", "--json"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["mcp_cache"]["fallback"], ["demo"])
        self.assertEqual(out["mcp_cache"]["ok"], ["healthy"])
        self.assertEqual(out["mcp_cache"]["failed"], ["failed"])
        self.assertEqual(out["mcp_cache"]["servers"], 3)

    def test_stats_and_doctor_runnable(self):
        indexer.build(self.conn, self.cfg, force=True)
        from skr import cli
        self.assertEqual(cli.main(["stats", "--json"]), 0)
        # doctor returns 1 when daemon not running, but must not crash
        rc = cli.main(["doctor", "--json"])
        self.assertIn(rc, (0, 1))


    # ------------------------------------------------------------------
    def test_rerank_blend_reorders_ties_within_ten_percent(self):
        from skr import rerank
        cands = [
            {"id": "a", "name": "a", "score": 0.80, "signals": {}},
            {"id": "b", "name": "b", "score": 0.79, "signals": {}},
        ]
        out = rerank._blend(cands, [0.0, 10.0])
        self.assertEqual([c["id"] for c in out], ["b", "a"])  # ColBERT wins the tie
        self.assertAlmostEqual(out[0]["score"], 0.80, delta=2e-4)   # band leader keeps its value
        self.assertAlmostEqual(out[1]["score"], 0.7999, delta=2e-4)
        self.assertEqual(out[0]["signals"]["colbert"], 10.0)

    def test_rerank_off_and_missing_model_never_fire(self):
        from skr import rerank
        cfg = dict(self.cfg)
        cfg["route"] = dict(cfg.get("route") or {}, rerank="off")
        self.assertFalse(rerank.enabled(cfg))
        cfg["route"]["rerank"] = "auto"
        self.assertFalse(rerank.enabled(cfg))  # model not installed in the temp home
        cands = [{"id": "a", "score": 0.7, "signals": {}}, {"id": "b", "score": 0.7, "signals": {}}]
        self.assertEqual([c["id"] for c in rerank.rerank_candidates(self.conn, "q", cands, cfg)], ["a", "b"])

    def test_rerank_skips_when_top_gap_is_clear(self):
        from skr import rerank
        cands = [
            {"id": "a", "name": "a", "score": 0.90, "signals": {}},
            {"id": "b", "name": "b", "score": 0.60, "signals": {}},
        ]
        cfg = dict(self.cfg)
        cfg["route"] = dict(cfg.get("route") or {}, rerank="colbert")
        self.assertEqual([c["id"] for c in rerank.rerank_candidates(self.conn, "q", cands, cfg)], ["a", "b"])


def conn_all(conn, sql):
    return [dict(r) for r in conn.execute(sql).fetchall()]


if __name__ == "__main__":
    unittest.main()

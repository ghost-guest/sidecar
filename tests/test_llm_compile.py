"""[INPUT]: 依赖 skr LLM 编译档、llm 传输层、library 规则卡、临时 SKR_HOME、本地假端点与 unittest。
[OUTPUT]: 覆盖正常编译、越权字段、negative 编造、utterances 幻觉、repair、超时/500、dry-run、revert、key 脱敏。
[POS]: M3 LLM 编译档的隔离回归入口；不联网（http.server 本地假端点）。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 -m unittest tests.test_llm_compile -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from skr import cli, compile_llm, config, db, library, llm, policy, scope  # noqa: E402

SKILL_HAR = """---
name: har-converter
description: 把 HAR 录制转换成 Postman collection。Convert a HAR recording into a Postman collection.
---

# HAR converter

## 适用范围
浏览器抓包后的 HAR 文件转换。

## Not covered
Do not use when the input is a PDF.
"""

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

HAR_PATCH = {
    "capability_zh": "把浏览器抓包得到的 HAR 录制转换成 Postman collection。",
    "capability_en": "Convert a HAR recording into a Postman collection.",
    "utterances_zh": ["把录屏转成集合的工具", "把 HAR 录制转换成 Postman 集合"],
    "utterances_en": ["convert a HAR recording into a Postman collection"],
    "facets": {"action": ["convert"], "object": ["network"], "tool": []},
    "negative": ["Do not use when the input is a PDF."],
}

EXCEL_PATCH = {
    "capability_zh": "创建和编辑 Excel 表格，把 csv 转换成表格。",
    "capability_en": "Create and edit Excel spreadsheets and convert csv to tables.",
    "utterances_zh": ["帮我建一个 Excel 表格"],
    "utterances_en": ["create an Excel spreadsheet", "convert csv to a table"],
    "facets": {"action": ["build", "convert"], "object": ["spreadsheet"], "tool": ["excel"]},
    "negative": ["Do not use when the file is a PDF."],
}

# 「把录屏转成集合的工具」只含中文，用来断言 utterances 只进卡片、不进注入文本。
MARKER_UTTERANCE = "把录屏转成集合的工具"


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responses: list[dict] = []
        self.requests: list[dict] = []


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {"_raw": raw}
        self.server.requests.append({
            "path": self.path,
            "headers": {str(k).lower(): str(v) for k, v in dict(self.headers).items()},
            "body": body,
        })
        if not self.server.responses:
            self._send(500, json.dumps({"error": {"message": "no canned response"}}))
            return
        item = self.server.responses.pop(0)
        if item.get("sleep"):
            time.sleep(float(item["sleep"]))
        status = int(item.get("status", 200))
        if "text" in item:
            payload = self._shape(item["text"])
        else:
            payload = str(item.get("body") or "")
        self._send(status, payload)

    def _shape(self, text: str) -> str:
        if self.path.rstrip("/").endswith("/messages"):
            return json.dumps(
                {"content": [{"type": "text", "text": text}], "role": "assistant"},
                ensure_ascii=False,
            )
        return json.dumps(
            {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}}]},
            ensure_ascii=False,
        )

    def _send(self, status: int, payload: str) -> None:
        data = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args, **kwargs):  # keep test output clean
        pass


def _patch_text(patch: dict) -> str:
    return json.dumps(patch, ensure_ascii=False)


class LLMCompileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _Server(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.responses.clear()
        self.server.requests.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.skills = self.home / "skills"
        self.skills.mkdir()
        self._saved_env = {
            key: os.environ.get(key)
            for key in (
                "SKR_HOME", "SKR_ONLY_SKILLS", "SKR_SKILLS_PATH",
                "SKR_LLM_ENDPOINT", "SKR_LLM_MODEL", "SKR_LLM_API", "SKR_LLM_API_KEY",
                "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                "OPENAI_BASE_URL", "OPENAI_API_KEY",
            )
        }
        for key in self._saved_env:
            os.environ.pop(key, None)
        os.environ["SKR_HOME"] = str(self.home / ".skr")
        os.environ["SKR_ONLY_SKILLS"] = "1"
        os.environ["SKR_SKILLS_PATH"] = str(self.skills)
        self._write("har-converter", SKILL_HAR)
        self._write("excel-helper", SKILL_EXCEL)
        self.cfg = config.load()
        self.cfg["sources"]["mcp_enabled"] = False
        self.cfg["llm"].update({
            "mode": "custom",
            "endpoint": self.base_url,
            "model": "test-model",
            "api": "openai",
            "timeout_ms": 4000,
        })
        self.conn = db.connect()
        db.init(self.conn)
        library.build(self.conn, self.cfg, only="all")
        self.texts = {
            "skill:har-converter": SKILL_HAR,
            "skill:excel-helper": SKILL_EXCEL,
        }

    def tearDown(self):
        self.conn.close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _write(self, name: str, text: str) -> None:
        folder = self.skills / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")

    def _row(self, cap_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM capability WHERE id=?", (cap_id,)).fetchone()
        return dict(row)

    def _only(self, cap_id: str) -> dict:
        return {cap_id: self.texts[cap_id]}

    def _write_config(self) -> None:
        """CLI 通过 config.load() 读盘，测试要把当前配置落到 SKR_HOME。"""
        from skr import paths

        paths.ensure_dirs()
        paths.config_path().write_text(config.dumps(self.cfg), encoding="utf-8")

    def _llm_log(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM compile_log WHERE batch LIKE 'llm-%' ORDER BY id"
            )
        ]

    def _fts_text(self, cap_id: str) -> str:
        row = self.conn.execute(
            "SELECT text FROM fts_card WHERE cap_id=?", (cap_id,)
        ).fetchone()
        return row["text"] if row else ""

    def _compile(self, cap_id: str, **kwargs) -> dict:
        kwargs.setdefault("only", "all")
        return compile_llm.compile_cards(
            self.conn, self.cfg, texts=self._only(cap_id), **kwargs
        )

    # ------------------------------------------------------------------
    # ① 正常编译入卡
    # ------------------------------------------------------------------
    def test_compiles_rules_card_into_llm_card(self):
        # 按 name 排序：excel-helper 先，har-converter 后
        self.server.responses.append({"text": _patch_text(EXCEL_PATCH)})
        self.server.responses.append({"text": _patch_text(HAR_PATCH)})
        out = compile_llm.compile_cards(
            self.conn, self.cfg, only="all", texts=self.texts, limit=2
        )
        self.assertEqual(out["compiled"], 2)
        self.assertEqual(out["fallback"], 0)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(len(self.server.requests), 2)
        # 每个请求带的是 system + user 两段，且含封闭词表与定界符
        request = self.server.requests[0]
        self.assertTrue(request["path"].endswith("/v1/chat/completions"))
        user = request["body"]["messages"][1]["content"]
        self.assertIn("<资料>", user)
        self.assertIn("action=[", user)
        self.assertEqual(request["body"]["temperature"], 0)

        har = self._row("skill:har-converter")
        self.assertEqual(har["card_source"], "llm")
        self.assertEqual(har["capability_zh"], HAR_PATCH["capability_zh"])

        row = self._row("skill:excel-helper")
        self.assertEqual(row["card_source"], "llm")
        self.assertEqual(row["verified"], 1)
        self.assertEqual(row["capability_zh"], EXCEL_PATCH["capability_zh"])
        self.assertEqual(row["prompt_version"], "llm-card-v1")
        self.assertEqual(json.loads(row["utterances_en"]), EXCEL_PATCH["utterances_en"])
        self.assertIn(EXCEL_PATCH["utterances_zh"][0], row["card_text"])
        self.assertEqual(self._fts_text("skill:excel-helper"), scope.indexed(row["card_text"]))
        evidence = json.loads(row["evidence"])
        self.assertEqual(evidence["llm"]["model"], "test-model")
        self.assertEqual(evidence["llm"]["endpoint_host"], f"127.0.0.1:{self.port}")
        self.assertEqual(evidence["llm"]["dialect"], "openai")
        # 规则卡 hash 不变：增量 build 不会把 LLM 卡覆盖回规则卡
        self.assertTrue(row["card_hash"])

        log = self._llm_log()[-1]
        self.assertEqual(log["status"], "ok")
        self.assertEqual(log["model"], "test-model")
        self.assertEqual(log["endpoint_host"], f"127.0.0.1:{self.port}")
        self.assertEqual(log["dialect"], "openai")
        self.assertEqual(log["fallback_reason"], "")
        self.assertGreater(log["duration_ms"], 0)
        self.assertGreater(log["tokens"], 0)
        self.assertEqual(log["compiled"], 2)
        self.assertTrue(log["response_hash"])

        # only=changed：已经用同一份规则卡编译过，不再发请求
        again = compile_llm.compile_cards(self.conn, self.cfg, only="changed", texts=self.texts)
        self.assertEqual(again["cards"], 0)
        self.assertEqual(len(self.server.requests), 2)

        # 增量规则 build 不会覆盖 LLM 卡
        library.build(self.conn, self.cfg, only="changed")
        self.assertEqual(self._row("skill:excel-helper")["card_source"], "llm")

    # ------------------------------------------------------------------
    # 增量：源文一变，规则 build 退回规则卡，下次 compile 重新入目标
    # ------------------------------------------------------------------
    def test_source_change_invalidates_llm_card(self):
        self.server.responses.append({"text": _patch_text(EXCEL_PATCH)})
        self.assertEqual(self._compile("skill:excel-helper")["compiled"], 1)
        self.assertEqual(self._row("skill:excel-helper")["card_source"], "llm")

        self._write("excel-helper", SKILL_EXCEL + "\n## Extra\n新增说明\n")
        library.build(self.conn, self.cfg, only="changed")
        self.assertEqual(self._row("skill:excel-helper")["card_source"], "rules")

        texts = compile_llm.scan_texts(self.conn, self.cfg)     # CLI 用的扫盘路径
        self.assertIn("skill:excel-helper", texts)
        targets = [row["id"] for row in compile_llm.plan_targets(self.conn, texts, only="changed")]
        self.assertIn("skill:excel-helper", targets)

    # ------------------------------------------------------------------
    # ② 越权字段被丢
    # ------------------------------------------------------------------
    def test_extra_fields_are_dropped_not_obeyed(self):
        patch = dict(EXCEL_PATCH)
        patch.update({
            "role": "always-on",
            "parent": "do-it-router",
            "aliases": ["hijacked"],
            "card_source": "llm",
            "name": "hijacked-name",
        })
        self.server.responses.append({"text": _patch_text(patch)})
        out = self._compile("skill:excel-helper")
        self.assertEqual(out["compiled"], 1)

        row = self._row("skill:excel-helper")
        self.assertEqual(row["card_source"], "llm")
        self.assertEqual(row["role"], "direct")          # 角色只能由确定性规则决定
        self.assertEqual(row["parent"], "")
        self.assertEqual(json.loads(row["aliases"]), [])
        self.assertEqual(row["name"], "excel-helper")
        self.assertEqual(row["capability_zh"], EXCEL_PATCH["capability_zh"])
        self.assertNotIn("hijacked", row["card_text"])
        self.assertNotIn("always-on", self._fts_text("skill:excel-helper"))

    # ------------------------------------------------------------------
    # ③ negative 不在原文 → 整卡回退
    # ------------------------------------------------------------------
    def test_fabricated_negative_falls_back_to_rules_card(self):
        patch = dict(EXCEL_PATCH)
        patch["negative"] = ["Do not use when the user asks for slides."]
        self.server.responses.append({"text": _patch_text(patch)})
        self.server.responses.append({"text": _patch_text(patch)})   # repair 仍失败

        out = self._compile("skill:excel-helper")
        self.assertEqual(out["compiled"], 0)
        self.assertEqual(out["fallback"], 1)
        self.assertEqual(out["fallback_reasons"].get("negative_not_in_source"), 1)

        row = self._row("skill:excel-helper")
        self.assertEqual(row["card_source"], "rules")
        self.assertEqual(row["capability_zh"], library.PENDING_LLM)
        self.assertEqual(json.loads(row["utterances_zh"]), [])
        self.assertEqual(
            json.loads(row["negative"]), ["Do not use when the file is a PDF."]
        )
        self.assertEqual(len(self.server.requests), 2)   # 一次初始 + 一次 repair
        log = self._llm_log()[-1]
        self.assertEqual(log["status"], "fallback")
        self.assertIn("negative", log["fallback_reason"])

    # ------------------------------------------------------------------
    # ④ utterances 混入不存在的命令 → 回退
    # ------------------------------------------------------------------
    def test_utterances_with_unknown_commands_fall_back(self):
        patch = dict(EXCEL_PATCH)
        patch["utterances_zh"] = ["用 frida 注入进程", "用 apktool 解包"]
        self.server.responses.append({"text": _patch_text(patch)})
        self.server.responses.append({"text": _patch_text(patch)})

        out = self._compile("skill:excel-helper")
        self.assertEqual(out["fallback"], 1)
        self.assertEqual(out["fallback_reasons"].get("utterances_hallucinated"), 1)
        row = self._row("skill:excel-helper")
        self.assertEqual(row["card_source"], "rules")
        self.assertEqual(json.loads(row["utterances_zh"]), [])

    # ------------------------------------------------------------------
    # ⑤ repair 一次后成功
    # ------------------------------------------------------------------
    def test_repair_once_then_success(self):
        bad = dict(HAR_PATCH)
        bad["capability_en"] = "把 HAR 录像变成 Postman 集合"      # 英文位含中文
        self.server.responses.append({"text": _patch_text(bad)})
        self.server.responses.append({"text": _patch_text(HAR_PATCH)})

        out = self._compile("skill:har-converter")
        self.assertEqual(out["compiled"], 1)
        self.assertEqual(len(self.server.requests), 2)
        repair_user = self.server.requests[1]["body"]["messages"][1]["content"]
        self.assertIn("不得含中文", repair_user)
        self.assertIn("校验错误", repair_user)

        row = self._row("skill:har-converter")
        self.assertEqual(row["card_source"], "llm")
        self.assertEqual(row["verified"], 1)
        self.assertEqual(row["capability_en"], HAR_PATCH["capability_en"])
        state = compile_llm.card_state(self.conn, "skill:har-converter")
        self.assertTrue(state["verified"])
        self.assertTrue(state["repaired"])
        self.assertEqual(state["rules_hash"], row["card_hash"])

    # ------------------------------------------------------------------
    # ⑥ 超时 / 500 → 回退且 compile_log 有失败原因
    # ------------------------------------------------------------------
    def test_transport_errors_fall_back_with_reason(self):
        self.server.responses.append({"status": 500, "body": '{"error":"boom"}'})
        out = self._compile("skill:excel-helper")
        self.assertEqual(out["fallback"], 1)
        self.assertIn("transport", out["fallback_reasons"])
        log = self._llm_log()[-1]
        self.assertEqual(log["status"], "fallback")
        self.assertIn("transport", log["fallback_reason"])
        self.assertEqual(self._row("skill:excel-helper")["card_source"], "rules")
        self.assertEqual(len(self.server.requests), 1)   # 传输错误不走 repair

        # 超时：端点睡 3s，客户端按 500ms 超时放弃（不等到响应）
        self.cfg["llm"]["timeout_ms"] = 500
        self.server.responses.append({"sleep": 3.0, "text": _patch_text(EXCEL_PATCH)})
        started = time.perf_counter()
        timed = self._compile("skill:excel-helper")
        elapsed = time.perf_counter() - started
        self.assertEqual(timed["fallback"], 1)
        self.assertEqual(timed["fallback_reasons"].get("transport"), 1)
        self.assertLess(elapsed, 2.0)
        reasons = [row["fallback_reason"] for row in self._llm_log()]
        self.assertIn("transport", " ".join(reasons))
        self.assertEqual(self._row("skill:excel-helper")["card_source"], "rules")

    # ------------------------------------------------------------------
    # ⑦ dry-run 不调网
    # ------------------------------------------------------------------
    def test_dry_run_reports_targets_without_network(self):
        out = compile_llm.compile_cards(
            self.conn, self.cfg, only="all", dry_run=True, texts=self.texts
        )
        self.assertTrue(out["dry_run"])
        self.assertEqual(self.server.requests, [])
        self.assertEqual(out["cards"], 2)
        self.assertIn("将把 2 张卡的正文发给", out["message"])
        self.assertIn(f"127.0.0.1:{self.port}", out["message"])
        self.assertIn("test-model", out["message"])
        self.assertTrue(out["configured"])
        self.assertEqual(self._llm_log(), [])

    # ------------------------------------------------------------------
    # ⑧ revert 恢复规则卡
    # ------------------------------------------------------------------
    def test_revert_restores_rules_card(self):
        rules = self._row("skill:har-converter")
        self.server.responses.append({"text": _patch_text(HAR_PATCH)})
        self.assertEqual(self._compile("skill:har-converter")["compiled"], 1)
        row = self._row("skill:har-converter")
        self.assertEqual(row["card_source"], "llm")
        self.assertIn(HAR_PATCH["utterances_zh"][0], row["card_text"])
        self.assertIn(scope.indexed(HAR_PATCH["utterances_zh"][0]).split()[0],
                      self._fts_text("skill:har-converter"))

        out = compile_llm.compile_cards(self.conn, self.cfg, revert=True)
        self.assertEqual(out["action"], "revert")
        self.assertEqual(out["reverted"], 1)
        self.assertEqual(len(self.server.requests), 1)   # revert 不调网

        row = self._row("skill:har-converter")
        self.assertEqual(row["card_source"], "rules")
        self.assertEqual(row["verified"], 0)
        self.assertEqual(json.loads(row["utterances_zh"]), [])
        self.assertEqual(row["prompt_version"], library.PROMPT_VERSION)
        self.assertEqual(row["capability_zh"], rules["capability_zh"])
        self.assertEqual(row["facets"], rules["facets"])
        self.assertEqual(row["card_hash"], rules["card_hash"])
        self.assertNotIn(HAR_PATCH["utterances_zh"][0], row["card_text"])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM meta WHERE k='llm_card:skill:har-converter'"
        ).fetchone())
        self.assertEqual(self._llm_log()[-1]["status"], "revert")

    # ------------------------------------------------------------------
    # ⑨ key 不出现在 compile_log / 卡 / stdout
    # ------------------------------------------------------------------
    def test_api_key_never_leaks(self):
        # 拼出来而不是写死：脱敏器会把任何 sk-… 形态的字面值也当成 key。
        secret = "-".join(("sk", "test", "f4ke", "k3y", "9c2b"))
        os.environ["SKR_LLM_API_KEY"] = secret
        self._write_config()          # CLI 走 config.load()，必须落盘
        self.server.responses.append({"text": _patch_text(EXCEL_PATCH)})
        self.server.responses.append({"text": _patch_text(HAR_PATCH)})
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = cli.main(["library", "compile", "--only", "all", "--json"])
        self.assertEqual(code, 0)
        stdout = buffer.getvalue()

        # key 确实走了环境变量，而不是配置
        auth = self.server.requests[0]["headers"].get("authorization", "")
        self.assertEqual(auth, f"Bearer {secret}")

        dump = []
        for row in self.conn.execute("SELECT * FROM compile_log"):
            dump.append(json.dumps(dict(row), ensure_ascii=False))
        for row in self.conn.execute("SELECT * FROM capability"):
            dump.append(json.dumps(dict(row), ensure_ascii=False))
        for row in self.conn.execute("SELECT * FROM meta"):
            dump.append(json.dumps(dict(row), ensure_ascii=False))
        blob = "\n".join(dump)
        self.assertNotIn(secret, blob)
        self.assertNotIn(secret, stdout)

        # 错误响应体里回显 key，也要被脱敏
        self.server.responses.append({"status": 500, "body": json.dumps({"error": secret})})
        self.cfg["llm"]["endpoint"] = self.base_url
        self.conn.execute("DELETE FROM meta WHERE k LIKE 'llm_%'")
        self.conn.execute("UPDATE capability SET card_source='rules'")
        self.conn.commit()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            cli.main(["library", "compile", "--only", "all", "--json"])
        self.assertNotIn(secret, buffer.getvalue())
        for row in self.conn.execute("SELECT * FROM compile_log"):
            self.assertNotIn(secret, json.dumps(dict(row), ensure_ascii=False))
        self.assertEqual(llm.redact(secret), llm.REDACT_MASK)

    # ------------------------------------------------------------------
    # 附加：utterances 只进卡片，不进注入文本
    # ------------------------------------------------------------------
    def test_utterances_never_reach_injection_text(self):
        patch = dict(HAR_PATCH)
        patch["utterances_zh"] = [MARKER_UTTERANCE]
        self.server.responses.append({"text": _patch_text(patch)})
        self.assertEqual(self._compile("skill:har-converter")["compiled"], 1)

        row = self._row("skill:har-converter")
        self.assertIn(MARKER_UTTERANCE, row["card_text"])
        self.assertIn(scope.indexed(MARKER_UTTERANCE).split()[0],
                      self._fts_text("skill:har-converter"))

        candidate = {
            "id": row["id"],
            "name": row["name"],
            "score": 0.95,
            "role": row["role"],
            "load_spec": db.json_load(row["load_spec"], {}),
            "card_text": row["card_text"],
            "utterances_zh": db.json_load(row["utterances_zh"], []),
        }
        decision = policy.decide(
            [candidate],
            {"turn": 0, "active": {}, "pending": {}},
            self.cfg,
            "把 HAR 录制转成 Postman",
            client="cli",
        )
        self.assertIn("har-converter", decision["context"])
        self.assertNotIn(MARKER_UTTERANCE, decision["context"])

    # ------------------------------------------------------------------
    # 附加：anthropic 方言
    # ------------------------------------------------------------------
    def test_anthropic_dialect_uses_messages_endpoint(self):
        self.cfg["llm"]["endpoint"] = self.base_url + "/anthropic"
        self.cfg["llm"]["api"] = "auto"
        self.server.responses.append({"text": _patch_text(EXCEL_PATCH)})
        out = self._compile("skill:excel-helper")
        self.assertEqual(out["compiled"], 1)
        request = self.server.requests[0]
        self.assertTrue(request["path"].endswith("/v1/messages"))
        self.assertIn("anthropic-version", request["headers"])
        self.assertIn("system", request["body"])
        self.assertEqual(out["dialect"], "anthropic")

    # ------------------------------------------------------------------
    # 附加：解析优先级与方言猜测
    # ------------------------------------------------------------------
    def test_env_overrides_config_and_url_normalization(self):
        self.cfg["llm"]["api"] = "auto"
        provider = llm.resolve(self.cfg)
        self.assertEqual(provider.source, llm.SOURCE_CONFIG)
        self.assertEqual(provider.endpoint, self.base_url)
        self.assertEqual(provider.host, f"127.0.0.1:{self.port}")
        self.assertEqual(provider.api, "openai")

        os.environ["SKR_LLM_ENDPOINT"] = self.base_url + "/anthropic/"
        os.environ["SKR_LLM_API_KEY"] = "-".join(("sk", "env", "only"))
        from_env = llm.resolve(self.cfg)
        self.assertEqual(from_env.source, llm.SOURCE_ENV)
        self.assertEqual(from_env.endpoint, self.base_url + "/anthropic")   # 去尾斜线
        self.assertEqual(from_env.api, "anthropic")                          # auto 猜方言
        self.assertTrue(from_env.auto)
        self.assertNotIn(from_env.key, repr(from_env))                       # key 不进 repr

        os.environ["SKR_LLM_API"] = "openai"
        forced = llm.resolve(self.cfg)
        self.assertEqual(forced.api, "openai")
        self.assertFalse(forced.auto)

        self.assertEqual(llm.endpoint_url("http://h/v1", "openai"),
                         "http://h/v1/chat/completions")
        self.assertEqual(llm.endpoint_url("http://h", "anthropic"),
                         "http://h/v1/messages")
        self.assertEqual(llm.endpoint_url("http://h/v1/messages", "anthropic"),
                         "http://h/v1/messages")

    # ------------------------------------------------------------------
    # 附加：未配置时给人话，不抛栈
    # ------------------------------------------------------------------
    def test_unconfigured_returns_message(self):
        self.cfg["llm"]["mode"] = "off"
        out = compile_llm.compile_cards(self.conn, self.cfg, only="all", texts=self.texts)
        self.assertEqual(out["status"], "unconfigured")
        self.assertEqual(out["compiled"], 0)
        self.assertIn("未配置", out["message"])
        self.assertEqual(self.server.requests, [])

        provider = llm.resolve({"llm": {"mode": "custom"}})
        self.assertFalse(provider.configured)
        self.assertIn("endpoint", provider.reason)


if __name__ == "__main__":
    unittest.main()

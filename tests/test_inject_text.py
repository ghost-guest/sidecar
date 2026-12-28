"""[INPUT]: 直接构造候选字典，调用 policy.decide / policy._inject_block。
[OUTPUT]: 校验 T2.5/T2.7 的注入文案：skill 行、单 MCP 行、同 server 折叠、无匹配返回空串。
[POS]: 文案回归，不读库不联网。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 -m unittest tests.test_inject_text -v
"""
from __future__ import annotations

import unittest

from skr import policy

CFG = {
    "route": {
        "inject_threshold": 0.72,
        "hint_threshold": 0.55,
        "max_inject_skills": 2,
        "max_inject_tokens": 400,
        "sticky_reminder_every": 10,
    }
}


def skill(name: str, score: float = 0.9, path: str = "/x/SKILL.md") -> dict:
    return {
        "id": f"skill:{name}", "name": name, "score": score, "role": "direct",
        "load_spec": {"type": "skill", "path": path},
    }


def mcp(server: str, tool: str, score: float = 0.9, summary: str = "") -> dict:
    return {
        "id": f"mcp:{server}:{tool}", "name": f"{server}:{tool}", "score": score,
        "role": "mcp-tool", "summary": summary,
        "load_spec": {"type": "mcp", "server": server, "tool": tool},
    }


class InjectTextTest(unittest.TestCase):
    def test_skill_line_and_no_match_is_empty(self) -> None:
        decision = policy.decide([], {"turn": 0, "active": {}}, CFG, "hi")
        self.assertEqual(decision["context"], "")

        decision = policy.decide([skill("pdf")], {"turn": 0, "active": {}}, CFG, "extract pdf")
        self.assertIn("必须先用 Read", decision["context"])
        self.assertIn("- `pdf` — 必须先 Read `/x/SKILL.md`", decision["context"])

    def test_single_mcp_tool_line_has_server_tool_and_purpose(self) -> None:
        c = mcp("jshook", "page-reload", summary="Reload the current page in the browser")
        line = policy._load_line(c)
        self.assertIn("MCP：jshook 的 page-reload", line)
        self.assertIn("Reload the current page", line)

    def test_same_server_tools_collapse_to_one_line_with_at_most_three_names(self) -> None:
        items = [
            mcp("jshook", f"tool-{i}", score=0.9 - i * 0.01)
            for i in range(5)
        ]
        text = policy._inject_block(items)
        lines = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), 1, text)
        self.assertIn("MCP：jshook 的", lines[0])
        self.assertIn("tool-0", lines[0])
        self.assertIn("tool-2", lines[0])
        self.assertNotIn("tool-3", lines[0])
        self.assertIn("等 5 个", lines[0])

    def test_skill_and_mcp_coexist_and_skill_line_comes_first(self) -> None:
        items = [mcp("jshook", "page-reload"), skill("pdf")]
        text = policy._inject_block(items)
        lines = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), 2)
        self.assertIn("`pdf`", lines[0])
        self.assertIn("MCP：jshook", lines[1])

    def test_purpose_is_truncated_to_sixty_chars(self) -> None:
        c = mcp("jshook", "page-reload", summary="x" * 200)
        self.assertLessEqual(len(policy._mcp_purpose(c)), 60)


if __name__ == "__main__":
    unittest.main()

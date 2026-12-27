"""[INPUT]: 通过临时目录 + monkeypatch `paths.IS_WIN` 在任意平台生成 Windows wrapper。
[OUTPUT]: 校验 .cmd wrapper 的 CRLF/UTF-8 参数/PYTHONPATH 与 Claude hook 注册命令。
[POS]: Windows 分支的跨平台单测（真机验收仍需 Windows 机器）。
[PROTOCOL]: Update this header on change, then check AGENTS.md

PYTHONPATH=src python3 -m unittest tests.test_windows_wrappers -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from skr import adapters, paths


class WindowsWrapperTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig = (paths.IS_WIN, paths.bin_dir, paths.python_exe)
        paths.IS_WIN = True
        paths.bin_dir = lambda: Path(self.tmp.name)  # type: ignore[assignment]
        paths.python_exe = lambda: r"C:\Python313\python.exe"  # type: ignore[assignment]
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        paths.IS_WIN, paths.bin_dir, paths.python_exe = self._orig

    def test_cmd_wrapper_is_crlf_utf8_and_forwards_args(self) -> None:
        written = adapters.write_wrappers()
        names = sorted(p.name for p in written)
        self.assertEqual(names, ["skr-codex.cmd", "skr-hook-claude.cmd", "skr-hook-codex.cmd", "skr-hook-openbitfun.cmd"])

        raw = (Path(self.tmp.name) / "skr-hook-claude.cmd").read_bytes()
        self.assertTrue(raw.startswith(b"@echo off\r\n"))
        self.assertNotIn(b"\r\r\n", raw)
        text = raw.decode("utf-8")
        self.assertIn("-X utf8", text)
        self.assertIn("-m skr hook claude %*", text)
        self.assertIn("PYTHONPATH=", text)
        self.assertIn("%PYTHONPATH%", text)
        self.assertIn(r"C:\Python313\python.exe", text)

    def test_openbitfun_hook_command_points_at_cmd_wrapper(self) -> None:
        entries = adapters.openbitfun_hook_entries()
        self.assertEqual(
            sorted(entries), ["PostToolUse", "SessionStart", "UserPromptSubmit"]
        )
        for event, entry in entries.items():
            command = entry["hooks"][0]["command"]
            self.assertIn("skr-hook-openbitfun.cmd", command, event)
            self.assertTrue(command.startswith('"'), command)
            again = json.loads(json.dumps(entry))["hooks"][0]["command"]
            self.assertEqual(again, command)


    def test_claude_hook_command_points_at_cmd_wrapper(self) -> None:
        entries = adapters.claude_hook_entries()
        self.assertEqual(
            sorted(entries), ["PostToolUse", "SessionStart", "UserPromptSubmit"]
        )
        for event, entry in entries.items():
            command = entry["hooks"][0]["command"]
            self.assertIn("skr-hook-claude.cmd", command, event)
            self.assertTrue(command.startswith('"'), command)
            # survives a JSON round-trip unchanged (settings.json is JSON)
            again = json.loads(json.dumps(entry))["hooks"][0]["command"]
            self.assertEqual(again, command)


if __name__ == "__main__":
    unittest.main()

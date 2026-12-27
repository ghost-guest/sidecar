# Windows 验收清单（T6.1）

状态（2026-12-27）：**静态部分已过，真机部分待跑**。本机是 macOS，没法跑 PowerShell / `.cmd`，下面把能在 macOS 上验证的都验了，剩下的是要在公司那台 Windows 上照着敲一遍的命令。

## 已在 macOS 上验证（跨平台单测）

`PYTHONPATH=src python3 -m unittest tests.test_windows_wrappers -v` → 2 条全过（monkeypatch `paths.IS_WIN=True`）：

- `write_wrappers()` 生成 `skr-hook-claude.cmd` / `skr-hook-codex.cmd` / `skr-hook-openbitfun.cmd`：`@echo off\r\n` 开头、CRLF 无 `\r\r\n`、带 `-X utf8`、`set "PYTHONPATH=…;%PYTHONPATH%"`、`%*` 透传参数、绝对 Python 路径。
- `claude_hook_entries()` 三个事件（UserPromptSubmit / SessionStart / PostToolUse）的命令都指向 `skr-hook-claude.cmd`，能原样过 JSON round-trip。
- `hook.run_cli()` 现在对 `sys.stdin/sys.stdout` 做 `reconfigure(encoding="utf-8")`（Windows 控制台默认 cp936/cp1252，光靠 `.cmd` 的 `-X utf8` 不够保险）。
- `daemon.pid_alive()` 有 `ctypes OpenProcess` 分支，不会在 Windows 上拿 `os.kill(pid, 0)` 误杀进程。
- `paths.spawn_detached()` 在 Windows 上用 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`，不依赖 `start_new_session`。
- `paths.venv_python()` 走 `venv\Scripts\python.exe`。
- `install.ps1` 只做：找 python ≥3.11 → `skr init` → `skr index --no-mcp` → 可选 `setup-vector` → `skr install claude` → `skr ensure` → `skr doctor`；无 admin、无 Git Bash 依赖。

## 要在 Windows 上跑的（逐条打勾）

```powershell
# 1. 安装（普通 PowerShell，不要管理员）
powershell -ExecutionPolicy Bypass -File install.ps1

# 2. 体检：tier / hooks / llm 三行都要有
python -m skr doctor
python -m skr library build          # 迁移 + 1316 张卡
python -m skr library stats          # 应显示 cards 1316 {'skill': 328, 'mcp_tool': 988}
python -m skr status

# 3. 路由冒烟（中文要正常，不能乱码）
python -m skr route "帮我把这份 PDF 里的表格提取出来"
python -m skr route --explain "打一场 AWD 靶场，帮我分派各个方向"   # 应显示 ctf-sandbox 进 hint，gate 带 ~relaxed

# 4. hook 冒烟（PowerShell 管道，注意 UTF-8）
'{"session_id":"win-smoke","prompt":"帮我把这份 PDF 里的表格提取出来"}' | & "$env:USERPROFILE\.skr\bin\skr-hook-claude.cmd" user-prompt
# 期望：输出一行 JSON，additionalContext 里有 pdf

# 5. 路径含空格/中文：把仓库放到 `D:\我的 项目\sidecar` 再跑 1–4
# 6. 无 Git Bash：确认上面全程只用了 PowerShell 和 cmd
# 7. OpenBitFun：python -m skr install openbitfun；确认 %APPDATA%\openbitfun\config\hooks.json 三个事件指向 skr-hook-openbitfun.cmd
```

## 已知待确认点

- `adapters.claude_hook_entries()` 在 Windows 上把路径里的 `\` 写成了 `\\`（`C:\\Users\\…`）。Windows 的路径解析一般能吃双反斜杠，但真机上如果 hook 报找不到文件，第一处就查这里（把 `.replace("\\", "\\\\")` 去掉即可）。
- 未在 Windows 上实测：SQLite WAL 在杀软扫描下的锁行为、`-X utf8` 在旧版 PowerShell 5.1 管道的表现。
- 真机跑完把结果贴回 `docs/roadmap.md` T6.1 并勾掉。

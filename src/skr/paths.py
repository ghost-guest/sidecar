"""Platform abstraction layer.

This is the ONLY module in skr allowed to branch on the operating system.
Everything else must go through these helpers so that macOS / Linux / Windows
behave identically.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = (not IS_WIN) and (not IS_MAC)


def home() -> Path:
    return Path.home()


def skr_home() -> Path:
    """Root of all skr state. SKR_HOME overrides (used by tests)."""
    env = os.environ.get("SKR_HOME")
    if env:
        return Path(env).expanduser()
    return home() / ".skr"


def db_path() -> Path:
    return skr_home() / "index.db"


def config_path() -> Path:
    return skr_home() / "config.toml"


def daemon_info_path() -> Path:
    return skr_home() / "daemon.json"


def log_path() -> Path:
    return skr_home() / "daemon.log"


def bin_dir() -> Path:
    return skr_home() / "bin"


def models_dir() -> Path:
    return skr_home() / "models"


def ensure_dirs() -> None:
    for p in (skr_home(), bin_dir(), models_dir()):
        p.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------
# skill sources
# --------------------------------------------------------------------------

# (relative path, priority, source name). Higher priority wins on name clash.
_SKILL_ROOTS = [
    ("~/.skr/skills", 100, "skr"),
    ("~/.claude/skills", 80, "claude"),
    ("~/.agents/skills", 60, "agents"),
    ("~/.codex/skills", 40, "codex"),
    ("~/.config/alma/skills", 40, "alma"),
]


def skill_roots(extra: list[str] | None = None) -> list[tuple[Path, int, str]]:
    """Return configured skill roots as (path, priority, source).

    SKR_SKILLS_PATH=/a:/b (os.pathsep separated) adds roots at priority 90.
    """
    out: list[tuple[Path, int, str]] = []
    seen: set[str] = set()

    env_extra = os.environ.get("SKR_SKILLS_PATH", "")
    only_env = os.environ.get("SKR_ONLY_SKILLS") == "1"
    for entry in [e for e in env_extra.split(os.pathsep) if e.strip()]:
        p = Path(entry).expanduser()
        out.append((p, 90, "env"))
        seen.add(str(p))

    if only_env:
        return out

    for rel, prio, source in _SKILL_ROOTS:
        p = Path(rel).expanduser()
        if str(p) in seen:
            continue
        out.append((p, prio, source))
        seen.add(str(p))

    for entry in extra or []:
        p = Path(entry).expanduser()
        if str(p) not in seen:
            out.append((p, 90, "config"))
            seen.add(str(p))

    return out


def mcp_config_paths(extra: list[str] | None = None) -> list[Path]:
    """MCP server definitions live in a few well-known places."""
    candidates = [
        "~/.config/alma/mcp.json",
        "~/.claude.json",
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for rel in candidates:
        p = Path(rel).expanduser()
        if p.exists() and str(p) not in seen:
            out.append(p)
            seen.add(str(p))
    for entry in extra or []:
        p = Path(entry).expanduser()
        if p.exists() and str(p) not in seen:
            out.append(p)
            seen.add(str(p))
    return out


# --------------------------------------------------------------------------
# process / detach
# --------------------------------------------------------------------------


def venv_python() -> Path | None:
    """Optional vector venv at ~/.skr/venv (created by `skr setup-vector`)."""
    base = skr_home() / "venv"
    cand = base / ("Scripts/python.exe" if IS_WIN else "bin/python")
    return cand if cand.exists() else None


def python_exe() -> str:
    v = venv_python()
    if v:
        return str(v)
    return sys.executable or ("python" if IS_WIN else "python3")


def spawn_detached(cmd: list[str], env: dict[str, str] | None = None) -> int:
    """Start a background process that survives the parent (daemon spawn)."""
    kwargs: dict = {"stdin": subprocess.DEVNULL, "env": env}
    if IS_WIN:
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


def no_window_flags() -> dict:
    """Extra kwargs for short-lived helper processes (MCP probing)."""
    if IS_WIN:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


# --------------------------------------------------------------------------
# hook entry points
# --------------------------------------------------------------------------


def hook_wrapper_names() -> dict[str, str]:
    return {
        "claude": "skr-hook-claude",
        "codex": "skr-hook-codex",
        "openbitfun": "skr-hook-openbitfun",
    }


def hook_entry(command: str) -> Path:
    """Absolute path of the hook wrapper script for the current OS."""
    name = hook_wrapper_names()[command]
    if IS_WIN:
        return bin_dir() / (name + ".cmd")
    return bin_dir() / name

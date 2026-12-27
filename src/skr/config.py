"""[INPUT]: 依赖 tomllib 与 paths 用户配置路径。
[OUTPUT]: 提供配置合并、资源档位和路由阈值。
[POS]: 配置层，为索引和路由提供运行参数。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import copy
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from . import paths

DEFAULTS: dict[str, Any] = {
    "core": {
        "port": 47821,
        "log_level": "info",
        "clients": ["claude-code", "codex"],
    },
    "footprint": {
        "tier": "auto",          # auto | lean | standard | strong
        "threads": 2,
        "max_chunks": 4000,
    },
    "daemon": {
        "poll_seconds": 60,
        "idle_unload_min": 10,
        "request_timeout_ms": 250,
    },
    "route": {
        "embed_model": "multilingual-e5-small",
        "rerank": "off",          # off | auto(装了就用) | colbert | llm
        "rerank_margin": 0.02,    # 只有 top1/top2 分差小于此值才精排
        "rerank_topk": 10,
        "llm_endpoint": "",
        "llm_model": "",
        "llm_timeout_ms": 2500,
        "inject_threshold": 0.72,
        "hint_threshold": 0.55,
        "max_inject_skills": 2,
        "max_inject_tokens": 400,
        "drift_threshold": 0.35,
        "cache_ttl_min": 45,
        "cache_max": 2000,
        "bm25_calibration": 10.0,
        "sticky_reminder_every": 10,
    },
    "sources": {
        "skills": [],
        "mcp_configs": [],
        "mcp_enabled": True,
        "mcp_timeout_s": 3,
    },
    "privacy": {
        "store_prompts": False,
        "redact_patterns": ["sk-", "ghp_", "password", "token"],
    },
    "clients": {
        "claude-code": {"enabled": True, "tier_bias": 0.0},
        "codex": {"enabled": True, "mode": "wrapper"},
        "cli": {"enabled": True, "tier_bias": 0.0},
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load() -> dict[str, Any]:
    data: dict[str, Any] = {}
    p = paths.config_path()
    if p.exists():
        try:
            with open(p, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:  # broken config must never take the router down
            print(f"[skr] config parse error ({p}): {exc}", file=sys.stderr)
            data = {}
    cfg = _deep_merge(DEFAULTS, data)
    cfg["_path"] = str(p)
    return cfg


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


# --------------------------------------------------------------------------
# footprint tiers
# --------------------------------------------------------------------------

def total_memory_gb() -> float:
    """Physical RAM in GB, cross-platform, best effort. 0.0 if unknown."""
    try:
        if sys.platform == "darwin":
            import subprocess
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2
            ).stdout.strip()
            return int(out) / (1024 ** 3)
        if os.name == "nt":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return stat.ullTotalPhys / (1024 ** 3)
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024 ** 2)
    except Exception:
        pass
    return 0.0


def detect_tier(cfg: dict) -> str:
    """Resolve footprint.tier=auto against physical memory."""
    want = str(get(cfg, "footprint.tier", "auto") or "auto").lower()
    if want in ("lean", "standard", "strong"):
        return want
    gb = total_memory_gb()
    if gb <= 0:
        return "lean"  # unknown hardware: stay cheap
    # measured: standard tier (e5-small int8) peaks around 600 MB RSS, so we
    # only enable it on machines where that is comfortable.
    if gb < 12:
        return "lean"
    if gb <= 24:
        return "standard"
    return "strong"


def vector_enabled(cfg: dict) -> bool:
    """Vectors need the optional deps AND a downloaded model."""
    tier = detect_tier(cfg)
    if tier == "lean":
        return False
    name = str(get(cfg, "route.embed_model", "multilingual-e5-small"))
    return (paths.models_dir() / name.replace("/", "_") / "manifest.json").exists()


# --------------------------------------------------------------------------
# writing (used by `skr init`)
# --------------------------------------------------------------------------


def dumps(cfg: dict) -> str:
    lines: list[str] = []

    def emit(prefix: str, d: dict) -> None:
        scalars = {k: v for k, v in d.items() if not isinstance(v, dict)}
        tables = {k: v for k, v in d.items() if isinstance(v, dict)}
        if prefix:
            lines.append("")
            lines.append(f"[{prefix}]")
        for k, v in scalars.items():
            lines.append(f"{k} = {_toml(v)}")
        for k, v in tables.items():
            emit(f"{prefix}.{k}" if prefix else k, v)

    emit("", {k: v for k, v in cfg.items() if not k.startswith("_")})
    return "\n".join(lines) + "\n"


def _toml(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def init_config(force: bool = False) -> Path:
    paths.ensure_dirs()
    p = paths.config_path()
    if p.exists() and not force:
        return p
    cfg = copy.deepcopy(DEFAULTS)
    p.write_text(dumps(cfg), encoding="utf-8")
    return p

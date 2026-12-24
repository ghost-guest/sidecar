"""[INPUT]: 依赖 sqlite3 与 paths 用户数据路径。
[OUTPUT]: 提供 SQLite schema、范围契约快照与索引代次。
[POS]: 持久化层，由索引、检索和会话模块共用。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS capability(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'skill',
  name TEXT,
  summary TEXT,
  triggers TEXT,
  body_digest TEXT,
  load_spec TEXT,
  source TEXT,
  paths TEXT,
  content_hash TEXT,
  tokens INTEGER DEFAULT 0,
  agents TEXT DEFAULT '["*"]',
  model_invocable INTEGER DEFAULT 1,
  priority INTEGER DEFAULT 0,
  mtime REAL DEFAULT 0,
  enabled INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS scope_contract(
  cap_id TEXT PRIMARY KEY,
  contract TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunk(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cap_id TEXT NOT NULL,
  ord INTEGER DEFAULT 0,
  text TEXT,
  tokens INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_chunk_cap ON chunk(cap_id);

CREATE VIRTUAL TABLE IF NOT EXISTS fts_chunk USING fts5(
  text, cap_id UNINDEXED, ord UNINDEXED, tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS vector(
  chunk_id INTEGER PRIMARY KEY,
  cap_id TEXT,
  dim INTEGER,
  vec BLOB
);
CREATE INDEX IF NOT EXISTS idx_vector_cap ON vector(cap_id);

CREATE TABLE IF NOT EXISTS session(
  sid TEXT PRIMARY KEY,
  client TEXT,
  cwd TEXT,
  state TEXT,
  updated REAL
);

CREATE TABLE IF NOT EXISTS decision(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,
  sid TEXT,
  client TEXT,
  prompt_hash TEXT,
  tier TEXT,
  scores TEXT,
  latency_ms REAL,
  used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,
  cap_id TEXT,
  sign INTEGER
);

CREATE TABLE IF NOT EXISTS prior(
  cap_id TEXT PRIMARY KEY,
  ema REAL DEFAULT 0.0,
  n INTEGER DEFAULT 0,
  updated REAL
);

CREATE TABLE IF NOT EXISTS mcp_cache(
  server TEXT PRIMARY KEY,
  tools TEXT,
  ok INTEGER,
  updated REAL
);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else paths.db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


# --------------------------------------------------------------------------
# meta
# --------------------------------------------------------------------------

def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, value),
    )


def generation(conn: sqlite3.Connection) -> int:
    try:
        return int(meta_get(conn, "generation", "0") or 0)
    except ValueError:
        return 0


def bump_generation(conn: sqlite3.Connection) -> int:
    g = generation(conn) + 1
    meta_set(conn, "generation", str(g))
    return g


def json_load(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


def now() -> float:
    return time.time()

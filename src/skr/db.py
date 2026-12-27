"""[INPUT]: 依赖 sqlite3 与 paths 用户数据路径。
[OUTPUT]: 提供 SQLite schema、幂等迁移、范围契约快照与索引代次。
[POS]: 持久化层，由索引、检索、编译和会话模块共用。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

from . import paths

SCHEMA_VERSION = "2"

_SCHEMA_CORE = """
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

# 图书馆表复用 fts_chunk 的分词器；从核心 schema 提取，避免第二处硬编码。
_FTS_TOKENIZER = re.search(r"tokenize='([^']+)'", _SCHEMA_CORE).group(1)

_SCHEMA_LIBRARY = f"""
CREATE VIRTUAL TABLE IF NOT EXISTS fts_card USING fts5(
  text, cap_id UNINDEXED, tokenize='{_FTS_TOKENIZER}'
);

CREATE TABLE IF NOT EXISTS shelf(
  id TEXT PRIMARY KEY,
  name TEXT,
  kind TEXT DEFAULT 'shelf',
  source TEXT DEFAULT 'rules',
  created REAL
);

CREATE TABLE IF NOT EXISTS shelf_member(
  shelf_id TEXT NOT NULL,
  cap_id TEXT NOT NULL,
  source TEXT DEFAULT 'rules',
  PRIMARY KEY (shelf_id, cap_id)
);
CREATE INDEX IF NOT EXISTS idx_shelf_member_cap ON shelf_member(cap_id);

CREATE TABLE IF NOT EXISTS compile_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL,
  batch TEXT,
  model TEXT,
  endpoint_host TEXT,
  dialect TEXT,
  status TEXT,
  duration_ms REAL,
  tokens INTEGER DEFAULT 0,
  fallback_reason TEXT,
  response_hash TEXT,
  compiled INTEGER DEFAULT 0,
  skipped INTEGER DEFAULT 0,
  deleted INTEGER DEFAULT 0
);
"""

SCHEMA = _SCHEMA_CORE + _SCHEMA_LIBRARY

# T0.3：旧库原地追加。顺序稳定，重复执行只补缺失列。
CAPABILITY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("aliases", "TEXT DEFAULT '[]'"),
    ("role", "TEXT DEFAULT 'direct'"),
    ("parent", "TEXT DEFAULT ''"),
    ("facets", "TEXT DEFAULT '{}'"),
    ("utterances_zh", "TEXT DEFAULT '[]'"),
    ("utterances_en", "TEXT DEFAULT '[]'"),
    ("card_text", "TEXT DEFAULT ''"),
    ("card_source", "TEXT DEFAULT ''"),
    ("card_hash", "TEXT DEFAULT ''"),
    ("prompt_version", "TEXT DEFAULT ''"),
    ("verified", "INTEGER DEFAULT 0"),
    # 卡片字段在库内的落点（源文可追溯，不依赖磁盘视图）
    ("capability_zh", "TEXT DEFAULT ''"),
    ("capability_en", "TEXT DEFAULT ''"),
    ("negative", "TEXT DEFAULT '[]'"),
    ("evidence", "TEXT DEFAULT '{}'"),
    ("server", "TEXT DEFAULT ''"),
    ("params_required", "TEXT DEFAULT '[]'"),
)


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else paths.db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init(conn: sqlite3.Connection) -> dict:
    """创建/迁移 schema。幂等；返回本次迁移的列与耗时。"""
    conn.executescript(SCHEMA)
    return migrate(conn)


def migrate(conn: sqlite3.Connection) -> dict:
    """把 T0.3 之前的库原地升到当前 schema。

    只在真的加了列或 schema_version 变化时写 meta，重复调用不会把首次迁移
    耗时覆盖成 0，验收时仍能读到真实成本。
    """
    started = time.perf_counter()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(capability)")}
    added: list[str] = []
    for name, ddl in CAPABILITY_COLUMNS:
        if name not in columns:
            conn.execute(f"ALTER TABLE capability ADD COLUMN {name} {ddl}")
            added.append(name)

    conn.executescript(_SCHEMA_LIBRARY)
    previous = meta_get(conn, "schema_version")
    elapsed_ms = (time.perf_counter() - started) * 1000
    if added or previous != SCHEMA_VERSION:
        meta_set(conn, "schema_version", SCHEMA_VERSION)
        meta_set(conn, "migrated_at", str(now()))
        meta_set(conn, "migration_ms", f"{elapsed_ms:.2f}")
        conn.commit()
    return {"schema_version": SCHEMA_VERSION, "added": added, "ms": round(elapsed_ms, 2)}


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

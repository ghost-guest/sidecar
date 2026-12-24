"""Per-session state: which capabilities are active, when they were mounted."""
from __future__ import annotations

import json
import sqlite3
import time


def _empty() -> dict:
    return {"turn": 0, "active": {}}


def load(conn: sqlite3.Connection, sid: str) -> dict:
    row = conn.execute("SELECT state FROM session WHERE sid=?", (sid,)).fetchone()
    if not row:
        return _empty()
    try:
        state = json.loads(row["state"] or "{}")
    except Exception:
        return _empty()
    state.setdefault("turn", 0)
    state.setdefault("active", {})
    return state


def save(conn: sqlite3.Connection, sid: str, client: str, cwd: str, state: dict) -> None:
    conn.execute(
        "INSERT INTO session(sid, client, cwd, state, updated) VALUES(?,?,?,?,?) "
        "ON CONFLICT(sid) DO UPDATE SET client=excluded.client, cwd=excluded.cwd, "
        "state=excluded.state, updated=excluded.updated",
        (sid, client, cwd or "", json.dumps(state, ensure_ascii=False), time.time()),
    )
    conn.commit()


def prune(conn: sqlite3.Connection, max_age_days: int = 14) -> int:
    cutoff = time.time() - max_age_days * 86400
    cur = conn.execute("DELETE FROM session WHERE updated < ?", (cutoff,))
    conn.commit()
    return cur.rowcount

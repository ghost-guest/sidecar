"""Router: retrieval + policy + session + cache in one call."""
from __future__ import annotations

import collections
import json
import sqlite3
import time

from . import config as cfgmod
from . import db, policy, retrieve, session, textutil


class Router:
    def __init__(self, cfg: dict | None = None, conn: sqlite3.Connection | None = None):
        self.cfg = cfg or cfgmod.load()
        self.conn = conn or db.connect()
        db.init(self.conn)
        self._embedder = None
        self._embedder_checked = False
        self._cand_cache: collections.OrderedDict[str, list] = collections.OrderedDict()
        self._cache_max = int(cfgmod.get(self.cfg, "route.cache_max", 2000))
        self._last_use = time.time()

    # ------------------------------------------------------------------
    def embedder(self):
        if not self._embedder_checked:
            self._embedder_checked = True
            if cfgmod.vector_enabled(self.cfg):
                try:
                    from . import embed
                    self._embedder = embed.get_embedder(self.cfg)
                except Exception:
                    self._embedder = None
        return self._embedder

    def _candidates(self, prompt: str) -> list[dict]:
        gen = db.generation(self.conn)
        key = textutil.sha1(f"{gen}|{textutil.norm(prompt)}")
        if key in self._cand_cache:
            self._cand_cache.move_to_end(key)
            return self._cand_cache[key]
        cands = retrieve.search(self.conn, prompt, self.cfg, embedder=self.embedder())
        self._cand_cache[key] = cands
        if len(self._cand_cache) > self._cache_max:
            self._cand_cache.popitem(last=False)
        return cands

    # ------------------------------------------------------------------
    def route(self, prompt: str, sid: str = "anon", client: str = "cli", cwd: str = "") -> dict:
        t0 = time.perf_counter()
        prompt = (prompt or "").strip()

        state = session.load(self.conn, sid)
        if not prompt:
            return {
                "sid": sid, "tier": "none", "inject": [], "hint": [], "sticky": [],
                "context": "", "turn": state.get("turn", 0), "latency_ms": 0.0,
            }

        cands = self._candidates(prompt)
        decision = policy.decide(cands, state, self.cfg, prompt, client=client)

        new_state = {"turn": decision["turn"], "active": decision["active"]}
        session.save(self.conn, sid, client, cwd, new_state)

        tier = "inject" if decision["inject"] else ("hint" if decision["hint"] else "none")
        latency_ms = (time.perf_counter() - t0) * 1000

        try:
            self.conn.execute(
                "INSERT INTO decision(ts, sid, client, prompt_hash, tier, scores, latency_ms) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    time.time(), sid, client, textutil.sha1(prompt),
                    tier,
                    json.dumps({
                        "inject": [c["id"] for c in decision["inject"]],
                        "hint": [c["id"] for c in decision["hint"]],
                        "sticky": [c["id"] for c in decision["sticky"]],
                        "top": [(c["id"], c["score"]) for c in cands[:5]],
                    }, ensure_ascii=False),
                    latency_ms,
                ),
            )
            self.conn.commit()
        except sqlite3.Error:
            pass

        return {
            "sid": sid,
            "turn": decision["turn"],
            "tier": tier,
            "inject": decision["inject"],
            "hint": decision["hint"],
            "sticky": decision["sticky"],
            "context": decision["context"],
            "latency_ms": round(latency_ms, 2),
            "candidates": [
                {"id": c["id"], "name": c["name"], "score": c["score"], "signals": c["signals"]}
                for c in cands[:8]
            ],
        }

    # ------------------------------------------------------------------
    def mark_loaded(self, sid: str, cap_id: str) -> bool:
        """Feedback: the model actually read/used a capability."""
        state = session.load(self.conn, sid)
        active = state.get("active") or {}
        active.setdefault(cap_id, {"at": time.time(), "anchor": "", "turns": 0, "score": 1.0})
        active[cap_id]["used"] = int(active[cap_id].get("used", 0)) + 1
        state["active"] = active
        session.save(self.conn, sid, "", "", state)
        self._bump_prior(cap_id, +1)
        return True

    def nope(self, cap_id: str) -> None:
        self._bump_prior(cap_id, -1, weight=0.3)

    def _bump_prior(self, cap_id: str, sign: int, weight: float = 0.1) -> None:
        row = self.conn.execute("SELECT ema, n FROM prior WHERE cap_id=?", (cap_id,)).fetchone()
        ema = float(row["ema"]) if row else 0.0
        n = int(row["n"]) if row else 0
        ema = ema * 0.9 + sign * weight
        ema = max(-2.0, min(2.0, ema))
        self.conn.execute(
            "INSERT INTO prior(cap_id, ema, n, updated) VALUES(?,?,?,?) "
            "ON CONFLICT(cap_id) DO UPDATE SET ema=excluded.ema, n=excluded.n, updated=excluded.updated",
            (cap_id, ema, n + 1, time.time()),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    def invalidate(self) -> None:
        self._cand_cache.clear()

    def reload_embedder(self) -> None:
        self._embedder = None
        self._embedder_checked = False

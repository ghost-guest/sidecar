"""[INPUT]: 依赖 capability 正文、ONNX 会话、分词器与 route.* 配置。
[OUTPUT]: 提供 ColBERT 晚期交互重排、候选分数微调与模型安装规格。
[POS]: 检索层之后的可选精排，仅在 top1/top2 分差小的模糊轮触发。
[PROTOCOL]: Update this header on change, then check AGENTS.md
"""
from __future__ import annotations

import collections
import json
import sqlite3
import urllib.request
from pathlib import Path

from . import config as cfgmod
from . import paths

# 只有 int8 的 ColBERT 小模型够快（~87ms/top-10，34MB），cross-encoder 在 CPU 上 1s/次不可用。
MODELS: dict[str, dict] = {
    "answerai-colbert-small-v1": {
        "repo": "answerdotai/answerai-colbert-small-v1",
        "files": ["model_int8.onnx", "tokenizer.json"],
        "size_mb": 34,
        "query_prefix": "[Q] ",
        "doc_prefix": "[D] ",
    },
}

_CACHE: dict[str, "ColBert"] = {}


class ColBert:
    """MaxSim late-interaction scorer; doc vectors are cached per capability."""

    def __init__(self, model_dir: Path, threads: int = 2, max_len: int = 256):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(threads))
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        self.session = ort.InferenceSession(
            str(model_dir / "model.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_len)
        self.cache: collections.OrderedDict[str, object] = collections.OrderedDict()
        self.cache_max = 4000

    def encode(self, text: str):
        enc = self.tokenizer.encode(text)
        ids = self.np.array([enc.ids], dtype=self.np.int64)
        feeds = {"input_ids": ids, "attention_mask": self.np.ones_like(ids)}
        if "token_type_ids" in self.input_names:
            feeds["token_type_ids"] = self.np.zeros_like(ids)
        vec = self.session.run(None, feeds)[0][0]
        return vec / self.np.clip(self.np.linalg.norm(vec, axis=-1, keepdims=True), 1e-9, None)

    def maxsim(self, q, d) -> float:
        """sum over query tokens of the best matching doc token (ColBERT MaxSim)."""
        sim = q @ d.T
        return float(sim.max(axis=1).sum())

    def score(self, query: str, docs: list[tuple[str, str]], query_prefix: str, doc_prefix: str) -> list[float]:
        q = self.encode(query_prefix + query)
        out = []
        for cap_id, text in docs:
            cached = self.cache.get(cap_id)
            if cached is None:
                cached = self.encode(doc_prefix + text)
                self.cache[cap_id] = cached
                if len(self.cache) > self.cache_max:
                    self.cache.popitem(last=False)
            else:
                self.cache.move_to_end(cap_id)
            out.append(self.maxsim(q, cached))
        return out


# ----------------------------------------------------------------------
def model_dir_for(name: str) -> Path:
    return paths.models_dir() / name.replace("/", "_")


def installed(name: str) -> bool:
    return (model_dir_for(name) / "manifest.json").exists()


def rerank_mode(cfg: dict) -> str:
    """auto -> use colbert when installed · off -> never · colbert -> require colbert."""
    return str(cfgmod.get(cfg, "route.rerank", "auto")).strip().lower()


def enabled(cfg: dict, name: str = "answerai-colbert-small-v1") -> bool:
    mode = rerank_mode(cfg)
    if mode in ("off", "none", "0", "false"):
        return False
    if cfgmod.detect_tier(cfg) == "lean":
        return False  # lean 档保持零依赖、不加载 onnx
    if mode in ("auto", "on", "colbert"):
        return installed(name)
    return False


def get(cfg: dict, name: str = "answerai-colbert-small-v1") -> "ColBert | None":
    if name in _CACHE:
        return _CACHE[name]
    d = model_dir_for(name)
    if not (d / "manifest.json").exists():
        return None
    try:
        r = ColBert(d, threads=int(cfgmod.get(cfg, "footprint.threads", 2)))
    except Exception:
        return None
    _CACHE[name] = r
    return r


def unload_all() -> None:
    _CACHE.clear()


# ----------------------------------------------------------------------
def _doc_texts(conn: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, name, summary, body_digest FROM capability WHERE id IN ({q})", ids
    ).fetchall()
    return {
        r["id"]: f"{r['name'] or ''}: {r['summary'] or ''}\n{(r['body_digest'] or '')[:1200]}"
        for r in rows
    }


def _blend(cands: list[dict], scores: list[float], margin: float = 0.02) -> list[dict]:
    """Let ColBERT order the tie group inside the margin band; nothing else moves.

    Scores only gain a 1e-4-per-rank epsilon, so tier thresholds (inject/hint) are
    untouched — a tie can be overturned, a clear leader cannot.
    """
    top = float(cands[0]["score"])
    group = [i for i, c in enumerate(cands) if float(c["score"]) >= top - margin]
    order = sorted(group, key=lambda i: -scores[i])  # ColBERT desc
    step = 1e-4
    for rank, i in enumerate(order):
        c = cands[i]
        c["signals"] = dict(c.get("signals") or {}, colbert=round(float(scores[i]), 3))
        # inside the band the base score only decided who got in, ColBERT decides order
        c["score"] = round(top - rank * step, 6)
    cands.sort(key=lambda c: c["score"], reverse=True)
    return cands


def rerank_candidates(conn: sqlite3.Connection, prompt: str, cands: list[dict], cfg: dict) -> list[dict]:
    """Rerank only when the top-2 gap is small; returns the (possibly reordered) list."""
    if len(cands) < 2:
        return cands
    top = float(cands[0]["score"])
    # 无候选跨过提示阈值的轮次（"今天天气怎么样"这类）精排没有意义，别花时间编码正文。
    if top < float(cfgmod.get(cfg, "route.hint_threshold", 0.55)):
        return cands
    margin = float(cfgmod.get(cfg, "route.rerank_margin", 0.02))
    if top - float(cands[1]["score"]) >= margin:
        return cands
    model = get(cfg)
    if model is None:
        return cands
    topk = max(2, int(cfgmod.get(cfg, "route.rerank_topk", 10)))
    head, tail = cands[:topk], cands[topk:]
    spec = MODELS["answerai-colbert-small-v1"]
    texts = _doc_texts(conn, [c["id"] for c in head])
    docs = [(c["id"], texts.get(c["id"], c.get("name", ""))) for c in head]
    try:
        scores = model.score(prompt, docs, spec["query_prefix"], spec["doc_prefix"])
    except Exception:
        return cands
    return _blend(head, scores, margin) + tail


# ----------------------------------------------------------------------
def install_model(name: str, log=None) -> Path:
    """Download a rerank model (huggingface.co, falling back to hf-mirror.com)."""
    log = log or (lambda *a: None)
    if name not in MODELS:
        raise SystemExit(f"unknown rerank model: {name}. known: {', '.join(MODELS)}")
    spec = MODELS[name]
    d = model_dir_for(name)
    d.mkdir(parents=True, exist_ok=True)
    for rel in spec["files"]:
        dest = d / ("model.onnx" if rel.endswith(".onnx") else Path(rel).name)
        if dest.exists() and dest.stat().st_size > 0:
            continue
        log(f"downloading {spec['repo']}/{rel}")
        _download(f"{spec['repo']}/resolve/main/{rel}", dest)
    (d / "manifest.json").write_text(
        json.dumps({"model": name, "size_mb": spec["size_mb"], "kind": "rerank",
                    "installed_at": __import__("time").time()}, indent=2),
        encoding="utf-8",
    )
    return d


def _download(rel: str, dest: Path, log=None) -> None:
    """huggingface.co first; mainland networks usually need hf-mirror.com (or SKR_HF_ENDPOINT)."""
    import os
    import sys

    log = log or (lambda *a: None)
    env = os.environ.get("SKR_HF_ENDPOINT", "").rstrip("/")
    bases = ([env] if env else []) + ["https://huggingface.co", "https://hf-mirror.com"]
    tmp = dest.with_suffix(dest.suffix + ".part")
    err: Exception | None = None
    for base in bases:
        try:
            req = urllib.request.Request(f"{base}/{rel}", headers={"User-Agent": "skr/0.1"})
            with urllib.request.urlopen(req, timeout=20) as r, open(tmp, "wb") as f:
                while True:
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    f.write(buf)
            tmp.replace(dest)
            return
        except Exception as e:  # try next mirror
            err = e
            print(f"  mirror failed ({base}): {type(err).__name__}", file=sys.stderr)
    raise SystemExit(f"download failed for {rel}: {err}")

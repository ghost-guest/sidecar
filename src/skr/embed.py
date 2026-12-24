"""Optional embedding backend (standard / strong tiers).

Deps: numpy + onnxruntime + tokenizers (installed only for vector tiers).
Models are downloaded on demand by `skr models install`.
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Iterable

from . import config as cfgmod
from . import paths

# Known-good ONNX models on HuggingFace (Xenova mirrors).
MODELS: dict[str, dict] = {
    "multilingual-e5-small": {
        "repo": "Xenova/multilingual-e5-small",
        "files": ["onnx/model_quantized.onnx", "tokenizer.json", "tokenizer_config.json", "config.json"],
        "dim": 384,
        "prefix": {"query": "query: ", "passage": "passage: "},
        "size_mb": 118,
    },
    "bge-small-zh-v1.5": {
        "repo": "Xenova/bge-small-zh-v1.5",
        "files": ["onnx/model_quantized.onnx", "tokenizer.json", "tokenizer_config.json", "config.json"],
        "dim": 512,
        "prefix": {"query": "为这个句子生成表示以用于检索相关文章：", "passage": ""},
        "size_mb": 24,
    },
}

_CACHE: dict[str, "Embedder"] = {}


class Embedder:
    def __init__(self, model_dir: Path, dim: int, prefix: dict | None = None, threads: int = 2):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.dim = dim
        self.prefix = prefix or {"query": "", "passage": ""}
        self.model_dir = model_dir

        model_path = model_dir / "model.onnx"
        tok_path = model_dir / "tokenizer.json"
        if not model_path.exists() or not tok_path.exists():
            raise FileNotFoundError(f"model not installed in {model_dir}")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(threads))
        opts.inter_op_num_threads = 1
        # keep RSS low on low-spec machines
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        self.session = ort.InferenceSession(
            str(model_path), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.tokenizer = Tokenizer.from_file(str(tok_path))
        self.tokenizer.enable_truncation(max_length=256)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

    def embed(self, texts: Iterable[str], kind: str = "passage") -> list:
        texts = list(texts)
        if not texts:
            return []
        pref = self.prefix.get(kind, "")
        encs = self.tokenizer.encode_batch([pref + t for t in texts])
        ids = self.np.array([e.ids for e in encs], dtype=self.np.int64)
        mask = self.np.array([e.attention_mask for e in encs], dtype=self.np.int64)
        feeds = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.input_names:
            feeds["token_type_ids"] = self.np.zeros_like(ids)
        out = self.session.run(None, feeds)
        last = out[0]  # (batch, seq, dim)
        m = mask[..., None].astype(self.np.float32)
        summed = (last * m).sum(axis=1)
        counts = self.np.clip(m.sum(axis=1), 1e-9, None)
        mean = summed / counts
        norms = self.np.linalg.norm(mean, axis=1, keepdims=True)
        normed = mean / self.np.clip(norms, 1e-9, None)
        return normed.astype(self.np.float32)

    def pack(self, vec) -> bytes:
        return self.np.asarray(vec, dtype=self.np.float32).tobytes()

    def unpack(self, blob: bytes):
        return self.np.frombuffer(blob, dtype=self.np.float32)


def model_dir_for(name: str) -> Path:
    return paths.models_dir() / name.replace("/", "_")


def installed_models() -> dict:
    out = {}
    for name in MODELS:
        d = model_dir_for(name)
        mf = d / "manifest.json"
        if mf.exists():
            try:
                out[name] = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                pass
    return out


def get_embedder(cfg: dict) -> Embedder | None:
    name = str(cfgmod.get(cfg, "route.embed_model", "multilingual-e5-small"))
    if name in _CACHE:
        return _CACHE[name]
    d = model_dir_for(name)
    spec = MODELS.get(name)
    if spec is None or not (d / "manifest.json").exists():
        return None
    try:
        emb = Embedder(
            d, dim=spec["dim"], prefix=spec.get("prefix"),
            threads=int(cfgmod.get(cfg, "footprint.threads", 2)),
        )
    except Exception:
        return None
    _CACHE[name] = emb
    return emb


def unload_all() -> None:
    _CACHE.clear()


def install_model(name: str, log=None) -> Path:
    """Download a model from HuggingFace into ~/.skr/models/<name>."""
    log = log or (lambda *a: None)
    if name not in MODELS:
        raise SystemExit(f"unknown model: {name}. known: {', '.join(MODELS)}")
    spec = MODELS[name]
    d = model_dir_for(name)
    d.mkdir(parents=True, exist_ok=True)
    base = f"https://huggingface.co/{spec['repo']}/resolve/main"
    for rel in spec["files"]:
        dest = d / ("model.onnx" if rel.endswith(".onnx") else Path(rel).name)
        legacy = d / Path(rel).name
        if not dest.exists() and legacy.exists():
            legacy.replace(dest)
        if dest.exists() and dest.stat().st_size > 0:
            continue
        url = f"{base}/{rel}"
        log(f"downloading {url}")
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "skr/0.1"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            while True:
                buf = r.read(1 << 20)
                if not buf:
                    break
                f.write(buf)
        tmp.replace(dest)
    manifest = {
        "model": name,
        "dim": spec["dim"],
        "size_mb": spec["size_mb"],
        "installed_at": __import__("time").time(),
    }
    (d / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return d

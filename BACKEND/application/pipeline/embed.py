"""Embedding backends. 'st' = sentence-transformers (real semantic model); 'hash' = deterministic hashing
vectors used in tests and as an explicit offline fallback (it is lexical, not semantic)."""
from __future__ import annotations

import hashlib
import re
from typing import Protocol

import numpy as np

from ..config import get_settings


class EmbeddingUnavailable(RuntimeError):
    pass


class Embedder(Protocol):
    model_id: str
    dim: int

    def encode(self, texts: list[str]) -> np.ndarray: ...


class HashEmbedder:
    dim = 384
    model_id = "hash-384-v1"

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            toks = re.findall(r"[a-z0-9]+", t.lower())
            feats = toks + [a + "_" + b for a, b in zip(toks, toks[1:])]
            for f in feats:
                h = int(hashlib.md5(f.encode()).hexdigest(), 16)
                out[i, h % self.dim] += 1.0 if (h >> 64) & 1 else -1.0
            n = np.linalg.norm(out[i])
            if n:
                out[i] /= n
        return out


class STEmbedder:
    dim = 384

    def __init__(self, name: str):
        self.model_id = name
        self._m = None

    def _load(self):
        if self._m is None:
            try:
                from sentence_transformers import SentenceTransformer
                self._m = SentenceTransformer(self.model_id)
            except Exception as e:
                raise EmbeddingUnavailable(f"Embedding model could not be loaded: {type(e).__name__}")
        return self._m

    def encode(self, texts: list[str]) -> np.ndarray:
        m = self._load()
        try:
            return np.asarray(m.encode(texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False),
                              dtype=np.float32)
        except Exception as e:
            raise EmbeddingUnavailable(f"Embedding failed: {type(e).__name__}")


_embedder: Embedder | None = None


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        s = get_settings()
        _embedder = HashEmbedder() if s.embedding_backend == "hash" else STEmbedder(s.embedding_model)
    return _embedder


def set_embedder(e: Embedder | None) -> None:
    global _embedder
    _embedder = e


def to_bytes(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


def from_bytes(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)

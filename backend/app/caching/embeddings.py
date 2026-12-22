"""Embedding providers for the semantic cache (ADR-0009).

- ``FastEmbedProvider`` (default): ``BAAI/bge-small-en-v1.5`` through fastembed (ONNX, CPU, no
  API key). The model (~130 MB) downloads on first use; it is warmed up in the background at
  startup and the semantic cache is skipped (``bypass``) until it is ready, so no request ever
  waits for a download.
- ``HashEmbeddingProvider``: deterministic hashed bag of words and character trigrams. It is
  *lexical*, not semantic: it exists so tests and CI exercise the full semantic-cache path without
  downloading a model. Do not use it in production.

Every provider returns L2-normalized vectors of ``EMBEDDING_DIMENSIONS`` so cosine similarity is
a dot product. A different dimension needs a new column (see DATABASE_DESIGN §3.9).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from typing import Any, Literal, Protocol

import anyio

from app.database.models.cache import EMBEDDING_DIMENSIONS
from app.observability.logging import get_logger

log = get_logger("modelmesh.caching.embeddings")

EmbedderState = Literal["not_loaded", "loading", "ready", "error"]


class EmbeddingProvider(Protocol):
    model_id: str
    dimensions: int

    @property
    def state(self) -> EmbedderState: ...

    async def warm_up(self) -> None: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


class HashEmbeddingProvider:
    model_id = "hash-bow-trigram-384"
    dimensions = EMBEDDING_DIMENSIONS

    @property
    def state(self) -> EmbedderState:
        return "ready"

    async def warm_up(self) -> None:
        return None

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        words = re.findall(r"[a-z0-9]+", text.lower())
        features = words + [w[i : i + 3] for w in words for i in range(max(1, len(w) - 2))]
        for f in features:
            digest = hashlib.blake2b(f.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            vec[index] += 1.0 if digest[4] & 1 else -1.0
        return _normalize(vec)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class FastEmbedProvider:
    dimensions = EMBEDDING_DIMENSIONS

    def __init__(self, model_id: str = "BAAI/bge-small-en-v1.5", cache_dir: str | None = None):
        self.model_id = model_id
        self._cache_dir = cache_dir
        self._model: Any = None
        self._state: EmbedderState = "not_loaded"
        self._lock = asyncio.Lock()

    @property
    def state(self) -> EmbedderState:
        return self._state

    def _load(self) -> Any:
        from fastembed import TextEmbedding  # optional dependency (extra "semantic")

        return TextEmbedding(model_name=self.model_id, cache_dir=self._cache_dir)

    async def warm_up(self) -> None:
        async with self._lock:
            if self._state in ("ready", "error"):
                return
            self._state = "loading"
            try:
                self._model = await anyio.to_thread.run_sync(self._load)
            except Exception as exc:  # ImportError, download or ONNX failures
                self._state = "error"
                log.error(
                    "embedding_model_load_failed", model=self.model_id, error=type(exc).__name__
                )
                return
            self._state = "ready"
            log.info("embedding_model_ready", model=self.model_id)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._state != "ready":
            raise RuntimeError("embedding model is not loaded")
        model = self._model

        def run() -> list[list[float]]:
            return [_normalize([float(x) for x in v]) for v in model.embed(texts)]

        return await anyio.to_thread.run_sync(run)


def build_embedder(kind: str, cache_dir: str | None = None) -> EmbeddingProvider | None:
    if kind == "fastembed":
        return FastEmbedProvider(cache_dir=cache_dir)
    if kind == "hash":
        return HashEmbeddingProvider()
    return None

"""The real local embedding model against the default semantic threshold.

Opt-in (``pytest -m embeddings``): downloads BAAI/bge-small-en-v1.5 on first run. This is a
regression check on a handful of hand-picked pairs, not a benchmark of cache accuracy: it guards
the default ``cache_semantic_threshold`` (0.95) against a model or library change that would make
paraphrases miss or near-miss questions (same template, different entity or number) match.
"""

from __future__ import annotations

import os

import pytest

from app.caching.embeddings import FastEmbedProvider
from app.core.settings import Settings

pytestmark = pytest.mark.embeddings
DEFAULT_THRESHOLD: float = Settings.model_fields["cache_semantic_threshold"].default

PARAPHRASES = [
    ("What is the capital of France?", "Which city is the capital of France?"),
    ("How do I reverse a list in Python?", "What's the way to reverse a Python list?"),
    ("Summarize the plot of Hamlet.", "Give me a summary of Hamlet's plot."),
    ("what is the capital of france", "What is the capital of France?"),
]
NEAR_MISSES = [
    ("What is the capital of France?", "What is the capital of Germany?"),
    ("How do I reverse a list in Python?", "How do I sort a list in Python?"),
    ("Convert 10 miles to kilometers.", "Convert 20 miles to kilometers."),
    ("Is it safe to take ibuprofen with alcohol?", "Is it safe to take ibuprofen with coffee?"),
]


@pytest.fixture(scope="module")
async def embedder() -> FastEmbedProvider:
    e = FastEmbedProvider(cache_dir=os.environ.get("MM_EMBEDDING_CACHE_DIR"))
    await e.warm_up()
    assert e.state == "ready"
    return e


async def _similarity(e: FastEmbedProvider, a: str, b: str) -> float:
    va, vb = await e.embed([a, b])
    assert len(va) == e.dimensions == 384
    return sum(x * y for x, y in zip(va, vb, strict=True))


@pytest.mark.parametrize(("a", "b"), PARAPHRASES)
async def test_paraphrases_clear_the_default_threshold(
    embedder: FastEmbedProvider, a: str, b: str
) -> None:
    assert await _similarity(embedder, a, b) >= DEFAULT_THRESHOLD


@pytest.mark.parametrize(("a", "b"), NEAR_MISSES)
async def test_near_misses_stay_below_the_default_threshold(
    embedder: FastEmbedProvider, a: str, b: str
) -> None:
    assert await _similarity(embedder, a, b) < DEFAULT_THRESHOLD

"""Statistics for evaluation reports (LLD §12.4). Deterministic: every resampling uses a fixed
seed, so the same results always produce the same report."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

BOOTSTRAP_RESAMPLES = 2000
SEED = 20261222
ALPHA = 0.05
MIN_PAIRED = 30  # below this a comparison never declares a winner
_MAX_CELLS = 2_000_000  # bound memory per bootstrap chunk


def _rng() -> np.random.Generator:
    return np.random.default_rng(SEED)


def _bootstrap_means(values: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    n = len(values)
    chunk = max(1, min(BOOTSTRAP_RESAMPLES, _MAX_CELLS // n))
    out = np.empty(BOOTSTRAP_RESAMPLES)
    for start in range(0, BOOTSTRAP_RESAMPLES, chunk):
        size = min(chunk, BOOTSTRAP_RESAMPLES - start)
        idx = rng.integers(0, n, size=(size, n))
        out[start : start + size] = values[idx].mean(axis=1)
    return out


def _ci(samples: np.ndarray) -> tuple[float, float]:
    low, high = np.percentile(samples, [100 * ALPHA / 2, 100 * (1 - ALPHA / 2)])
    return float(low), float(high)


def describe(values: Sequence[float]) -> dict[str, Any]:
    """n, mean, sample std and a 95 % percentile-bootstrap CI of the mean."""
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "std": None, "ci95": None}
    arr = np.asarray(values, dtype=float)
    mean = float(arr.mean())
    std = float(arr.std(ddof=1)) if n > 1 else 0.0
    ci = _ci(_bootstrap_means(arr, _rng())) if n > 1 else (mean, mean)
    return {"n": n, "mean": mean, "std": std, "ci95": [ci[0], ci[1]]}


def wilson(successes: int, n: int, z: float = 1.959963984540054) -> tuple[float, float] | None:
    """Wilson score interval for a proportion (better than the normal approximation at small n
    and near 0 or 1)."""
    if n == 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar test: a binomial test on the discordant pairs (b = only A passed,
    c = only B passed) under H0: p = 0.5."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    log_half_n = -n * math.log(2)
    tail = sum(
        math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + log_half_n)
        for i in range(k + 1)
    )
    return min(1.0, 2 * tail)


def paired_difference(a: Sequence[float], b: Sequence[float]) -> dict[str, Any]:
    """Mean of (a - b) over paired items with a 95 % paired-bootstrap CI."""
    if len(a) != len(b):
        raise ValueError("paired samples must have the same length")
    n = len(a)
    if n == 0:
        return {"n": 0, "mean_diff": None, "ci95": None}
    diff = np.asarray(a, dtype=float) - np.asarray(b, dtype=float)
    mean = float(diff.mean())
    ci = _ci(_bootstrap_means(diff, _rng())) if n > 1 else (mean, mean)
    return {"n": n, "mean_diff": mean, "ci95": [ci[0], ci[1]]}


def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), q))

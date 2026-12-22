"""Statistics for evaluation reports (LLD §12.4) and experiment analysis (LLD §11).
Deterministic: every resampling uses a fixed seed, so the same data always produce the same
report."""

from __future__ import annotations

import math
from collections.abc import Sequence
from statistics import NormalDist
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


def _ci(samples: np.ndarray, alpha: float = ALPHA) -> tuple[float, float]:
    low, high = np.percentile(samples, [100 * alpha / 2, 100 * (1 - alpha / 2)])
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


def two_proportion_test(x_a: int, n_a: int, x_b: int, n_b: int, alpha: float) -> dict[str, Any]:
    """Two-sided two-proportion z-test of H0: p_a = p_b (pooled variance), plus a normal
    (unpooled) confidence interval at level 1 - alpha for p_b - p_a."""
    if n_a == 0 or n_b == 0:
        return {"diff": None, "p_value": None, "ci": None}
    p_a, p_b = x_a / n_a, x_b / n_b
    diff = p_b - p_a
    pooled = (x_a + x_b) / (n_a + n_b)
    se0 = math.sqrt(pooled * (1 - pooled) * (1 / n_a + 1 / n_b))
    p_value = 1.0 if se0 == 0 else math.erfc(abs(diff) / se0 / math.sqrt(2))
    z = NormalDist().inv_cdf(1 - alpha / 2)
    se = math.sqrt(p_a * (1 - p_a) / n_a + p_b * (1 - p_b) / n_b)
    return {"diff": diff, "p_value": p_value, "ci": [diff - z * se, diff + z * se]}


def mean_difference(a: Sequence[float], b: Sequence[float], alpha: float) -> dict[str, Any]:
    """Difference of means (b - a) of two independent samples with a percentile-bootstrap
    confidence interval at level 1 - alpha (each sample resampled separately)."""
    if not a or not b:
        return {"diff": None, "ci": None}
    arr_a = np.asarray(a, dtype=float)
    arr_b = np.asarray(b, dtype=float)
    diff = float(arr_b.mean() - arr_a.mean())
    if len(arr_a) < 2 or len(arr_b) < 2:
        return {"diff": diff, "ci": [diff, diff]}
    rng = _rng()
    samples = _bootstrap_means(arr_b, rng) - _bootstrap_means(arr_a, rng)
    low, high = _ci(samples, alpha)
    return {"diff": diff, "ci": [low, high]}

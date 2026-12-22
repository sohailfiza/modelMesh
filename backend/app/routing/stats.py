"""Rolling per-model latency and success statistics in Redis (LLD §4.4).

- ``stats:{ref}:lat``: list of the last ``LATENCY_SAMPLES`` successful latencies (ms).
- ``stats:{ref}:m:{minute}``: hash with ``ok`` / ``err`` counts; expires after 15 minutes.

Reads are cached in-process for a few seconds. If Redis is unavailable, stats are reported as
unknown and latency/availability strategies fall back to priority order; recording failures are
logged and counted, never raised into the request path.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Iterable
from dataclasses import dataclass

from redis.exceptions import RedisError

from app.core.redis import RedisClient
from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS

log = get_logger("modelmesh.routing.stats")

LATENCY_SAMPLES = 200
WINDOW_MINUTES = 5
BUCKET_TTL_S = 15 * 60


@dataclass(frozen=True, slots=True)
class ModelStats:
    samples: int = 0
    p50_ms: float | None = None
    p95_ms: float | None = None
    calls: int = 0
    errors: int = 0

    @property
    def success_rate(self) -> float | None:
        return (self.calls - self.errors) / self.calls if self.calls else None


def _percentile(sorted_values: list[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    return statistics.quantiles(sorted_values, n=100, method="inclusive")[int(q) - 1]


class ModelStatsStore:
    def __init__(self, redis: RedisClient, *, cache_ttl_s: float = 5.0) -> None:
        self._redis = redis
        self._cache_ttl_s = cache_ttl_s
        self._cache: dict[str, tuple[float, ModelStats]] = {}

    def _lat_key(self, ref: str) -> str:
        return self._redis.key("stats", ref, "lat")

    def _bucket_key(self, ref: str, minute: int) -> str:
        return self._redis.key("stats", ref, "m", str(minute))

    async def record(self, ref: str, *, ok: bool, latency_ms: float | None) -> None:
        minute = int(time.time() // 60)
        try:
            pipe = self._redis.client.pipeline(transaction=False)
            bucket = self._bucket_key(ref, minute)
            pipe.hincrby(bucket, "ok" if ok else "err", 1)
            pipe.expire(bucket, BUCKET_TTL_S)
            if ok and latency_ms is not None:
                pipe.lpush(self._lat_key(ref), round(latency_ms, 1))
                pipe.ltrim(self._lat_key(ref), 0, LATENCY_SAMPLES - 1)
            await pipe.execute()
        except RedisError as exc:
            DEPENDENCY_ERRORS.labels("redis", "stats_record").inc()
            log.warning("stats_record_failed", error=type(exc).__name__)

    async def get_many(self, refs: Iterable[str]) -> dict[str, ModelStats]:
        now = time.monotonic()
        out: dict[str, ModelStats] = {}
        missing = []
        for ref in refs:
            hit = self._cache.get(ref)
            if hit and now - hit[0] < self._cache_ttl_s:
                out[ref] = hit[1]
            else:
                missing.append(ref)
        if not missing:
            return out
        minute = int(time.time() // 60)
        try:
            pipe = self._redis.client.pipeline(transaction=False)
            for ref in missing:
                pipe.lrange(self._lat_key(ref), 0, -1)
                for m in range(minute - WINDOW_MINUTES + 1, minute + 1):
                    pipe.hmget(self._bucket_key(ref, m), "ok", "err")
            results = await pipe.execute()
        except RedisError as exc:
            DEPENDENCY_ERRORS.labels("redis", "stats_read").inc()
            log.warning("stats_read_failed", error=type(exc).__name__)
            return out | {ref: ModelStats() for ref in missing}
        step = 1 + WINDOW_MINUTES
        for i, ref in enumerate(missing):
            chunk = results[i * step : (i + 1) * step]
            lats = sorted(float(v) for v in chunk[0])
            ok = sum(int(b[0] or 0) for b in chunk[1:])
            err = sum(int(b[1] or 0) for b in chunk[1:])
            st = ModelStats(
                samples=len(lats),
                p50_ms=_percentile(lats, 50) if lats else None,
                p95_ms=_percentile(lats, 95) if lats else None,
                calls=ok + err,
                errors=err,
            )
            self._cache[ref] = (now, st)
            out[ref] = st
        return out

    def clear_cache(self) -> None:
        self._cache.clear()

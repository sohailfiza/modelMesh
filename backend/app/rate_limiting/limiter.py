"""Distributed rate limiting: RPM, TPM, concurrency, daily and monthly tokens (LLD §7.2).

Admission is one atomic step over every applicable scope (global, organization, project,
api_key, end_user). The script first checks every limit, and only if all pass does it increment
anything, so a request rejected at the project level never consumes org-level quota.

- RPM / TPM: sliding window approximated with two fixed one-minute buckets, the previous bucket
  weighted by the part of it still inside the window. TPM is pre-charged with
  ``estimated input + max output`` and corrected at settlement by ``actual - estimate``.
- Concurrency: a sorted set of leases scored by expiry; expired leases (crashed workers) are
  dropped before counting.
- Daily / monthly tokens: UTC calendar counters, corrected at settlement like TPM.

If Redis is unavailable, the same algorithm runs per process (``MemoryLimitBackend``). Limits
then apply per gateway replica instead of globally; that is logged and counted, and is the
documented trade-off for not failing every request during a Redis outage.
"""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from redis.exceptions import RedisError

from app.core.redis import RedisClient
from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS

log = get_logger("modelmesh.rate_limiting")

WINDOW_MS = 60_000
KINDS = ("rpm", "tpm", "concurrency", "daily_tokens", "monthly_tokens")
_TOKEN_KINDS = frozenset({"tpm", "daily_tokens", "monthly_tokens"})
OVERSIZE = -1  # retry_after marker: the request alone exceeds the limit; retrying cannot help


@dataclass(frozen=True, slots=True)
class ScopeLimits:
    """The limits that apply to one scope instance (e.g. one project)."""

    scope_type: str
    scope_key: str  # stable identity used in counter keys
    rpm: int | None = None
    tpm: int | None = None
    max_concurrent: int | None = None
    daily_tokens: int | None = None
    monthly_tokens: int | None = None

    def items(self) -> list[tuple[str, int]]:
        pairs = [
            ("rpm", self.rpm),
            ("tpm", self.tpm),
            ("concurrency", self.max_concurrent),
            ("daily_tokens", self.daily_tokens),
            ("monthly_tokens", self.monthly_tokens),
        ]
        return [(k, v) for k, v in pairs if v is not None]


@dataclass(frozen=True, slots=True)
class Check:
    kind: str
    scope_type: str
    limit: int
    key: str
    prev_key: str  # previous minute bucket (rpm/tpm); same as key otherwise
    reset_ms: int  # time until the counter resets (daily/monthly); used for Retry-After
    ttl_s: int


@dataclass(slots=True)
class Admission:
    """A granted admission. Pass it back to ``settle`` exactly once."""

    member: str
    est_tokens: int
    checks: list[Check] = field(default_factory=list)
    backend: str = "none"  # none | redis | memory
    settled: bool = False


class LimitExceededError(Exception):
    def __init__(self, check: Check, retry_after_ms: int) -> None:
        self.kind = check.kind
        self.scope_type = check.scope_type
        self.limit = check.limit
        self.oversize = retry_after_ms == OVERSIZE
        self.retry_after_s = None if self.oversize else max(1.0, retry_after_ms / 1000)
        super().__init__(f"{check.scope_type} {check.kind} limit {check.limit} exceeded")


def scope_key(
    scope_type: str,
    scope_id: uuid.UUID | None,
    *,
    org: uuid.UUID | None = None,
    end_user: str | None = None,
) -> str:
    if scope_type == "global":
        return "g"
    if scope_type == "end_user":
        digest = hashlib.sha256((end_user or "").encode()).hexdigest()[:24]
        return f"u:{org}:{digest}"
    return f"{scope_type[0]}:{scope_id}"


def _ms_until_next_day(now: datetime) -> int:
    nxt = datetime(now.year, now.month, now.day, tzinfo=UTC).timestamp() + 86_400
    return max(1, int((nxt - now.timestamp()) * 1000))


def _ms_until_next_month(now: datetime) -> int:
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    nxt = datetime(year, month, 1, tzinfo=UTC).timestamp()
    return max(1, int((nxt - now.timestamp()) * 1000))


def build_checks(scopes: list[ScopeLimits], now_ms: int, redis: RedisClient | None) -> list[Check]:
    def key(*parts: str) -> str:
        return redis.key("rl", *parts) if redis is not None else "rl:" + ":".join(parts)

    now = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
    bucket = now_ms // WINDOW_MS
    day, month = now.strftime("%Y%m%d"), now.strftime("%Y%m")
    checks: list[Check] = []
    for s in scopes:
        for kind, limit in s.items():
            if kind in ("rpm", "tpm"):
                k = key(s.scope_key, kind, str(bucket))
                pk = key(s.scope_key, kind, str(bucket - 1))
                checks.append(Check(kind, s.scope_type, limit, k, pk, 0, 2 * WINDOW_MS // 1000))
            elif kind == "concurrency":
                k = key(s.scope_key, "conc")
                checks.append(Check(kind, s.scope_type, limit, k, k, 1000, 0))
            elif kind == "daily_tokens":
                k = key(s.scope_key, "day", day)
                checks.append(
                    Check(kind, s.scope_type, limit, k, k, _ms_until_next_day(now), 2 * 86_400)
                )
            else:
                k = key(s.scope_key, "mon", month)
                checks.append(
                    Check(kind, s.scope_type, limit, k, k, _ms_until_next_month(now), 32 * 86_400)
                )
    return checks


# --- Redis backend -----------------------------------------------------------------------

_ADMIT_LUA = """
local now = tonumber(ARGV[1])
local member = ARGV[2]
local tokens = tonumber(ARGV[3])
local lease_ms = tonumber(ARGV[4])
local win = tonumber(ARGV[5])
local n = (#ARGV - 5) / 4
local frac = (now % win) / win
for i = 1, n do
  local base = 5 + (i - 1) * 4
  local kind = ARGV[base + 1]
  local limit = tonumber(ARGV[base + 2])
  local reset = tonumber(ARGV[base + 3])
  local k = KEYS[(i - 1) * 2 + 1]
  local pk = KEYS[(i - 1) * 2 + 2]
  if kind == 'rpm' or kind == 'tpm' then
    local cost = 1
    if kind == 'tpm' then cost = tokens end
    if cost > limit then return {0, i, -1} end
    local cur = tonumber(redis.call('GET', k) or '0')
    local prev = tonumber(redis.call('GET', pk) or '0')
    if prev * (1 - frac) + cur + cost > limit then
      return {0, i, win - (now % win)}
    end
  elseif kind == 'concurrency' then
    redis.call('ZREMRANGEBYSCORE', k, '-inf', now)
    if redis.call('ZCARD', k) + 1 > limit then return {0, i, reset} end
  else
    if tokens > limit then return {0, i, -1} end
    local cur = tonumber(redis.call('GET', k) or '0')
    if cur + tokens > limit then return {0, i, reset} end
  end
end
for i = 1, n do
  local base = 5 + (i - 1) * 4
  local kind = ARGV[base + 1]
  local ttl = tonumber(ARGV[base + 4])
  local k = KEYS[(i - 1) * 2 + 1]
  if kind == 'rpm' then
    redis.call('INCRBY', k, 1)
    redis.call('EXPIRE', k, ttl)
  elseif kind == 'concurrency' then
    redis.call('ZADD', k, now + lease_ms, member)
    redis.call('PEXPIRE', k, lease_ms)
  else
    redis.call('INCRBY', k, tokens)
    redis.call('EXPIRE', k, ttl)
  end
end
return {1, 0, 0}
"""

_SETTLE_LUA = """
local delta = tonumber(ARGV[1])
local member = ARGV[2]
local counters = tonumber(ARGV[3])
for i = 1, #KEYS do
  local k = KEYS[i]
  if i <= counters then
    if delta ~= 0 and redis.call('EXISTS', k) == 1 then
      local v = redis.call('INCRBY', k, delta)
      if v < 0 then redis.call('SET', k, 0, 'KEEPTTL') end
    end
  else
    redis.call('ZREM', k, member)
  end
end
return 1
"""


class LimitBackend(Protocol):
    async def admit(
        self, checks: list[Check], member: str, tokens: int, now_ms: int, lease_ms: int
    ) -> tuple[int, int]: ...  # (failed check index 0-based or -1, retry_after_ms)

    async def settle(self, checks: list[Check], member: str, delta: int) -> None: ...


class RedisLimitBackend:
    def __init__(self, redis: RedisClient) -> None:
        self._redis = redis
        self._admit = redis.client.register_script(_ADMIT_LUA)
        self._settle = redis.client.register_script(_SETTLE_LUA)

    async def admit(
        self, checks: list[Check], member: str, tokens: int, now_ms: int, lease_ms: int
    ) -> tuple[int, int]:
        keys: list[str] = []
        args: list[str | int] = [now_ms, member, tokens, lease_ms, WINDOW_MS]
        for c in checks:
            keys += [c.key, c.prev_key]
            args += [c.kind, c.limit, c.reset_ms, c.ttl_s]
        ok, index, retry = await self._admit(keys=keys, args=args)
        return (-1, 0) if int(ok) == 1 else (int(index) - 1, int(retry))

    async def settle(self, checks: list[Check], member: str, delta: int) -> None:
        counters = [c.key for c in checks if c.kind in _TOKEN_KINDS]
        leases = [c.key for c in checks if c.kind == "concurrency"]
        if not counters and not leases:
            return
        await self._settle(keys=counters + leases, args=[delta, member, len(counters)])


class MemoryLimitBackend:
    """Per-process equivalent of the Lua scripts. Each method runs without awaiting, so it is
    atomic with respect to other coroutines in the same event loop."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._counters: dict[str, tuple[int, float]] = {}  # key -> (value, expires_at)
        self._leases: dict[str, dict[str, int]] = {}  # key -> member -> expiry ms

    def _get(self, key: str) -> int:
        item = self._counters.get(key)
        if item is None:
            return 0
        if item[1] <= self._clock():
            del self._counters[key]
            return 0
        return item[0]

    def _incr(self, key: str, by: int, ttl_s: int) -> None:
        self._counters[key] = (max(0, self._get(key) + by), self._clock() + ttl_s)

    async def admit(
        self, checks: list[Check], member: str, tokens: int, now_ms: int, lease_ms: int
    ) -> tuple[int, int]:
        frac = (now_ms % WINDOW_MS) / WINDOW_MS
        for i, c in enumerate(checks):
            if c.kind in ("rpm", "tpm"):
                cost = 1 if c.kind == "rpm" else tokens
                if cost > c.limit:
                    return i, OVERSIZE
                if self._get(c.prev_key) * (1 - frac) + self._get(c.key) + cost > c.limit:
                    return i, WINDOW_MS - now_ms % WINDOW_MS
            elif c.kind == "concurrency":
                leases = self._leases.setdefault(c.key, {})
                for m in [m for m, exp in leases.items() if exp <= now_ms]:
                    del leases[m]
                if len(leases) + 1 > c.limit:
                    return i, c.reset_ms
            else:
                if tokens > c.limit:
                    return i, OVERSIZE
                if self._get(c.key) + tokens > c.limit:
                    return i, c.reset_ms
        for c in checks:
            if c.kind == "rpm":
                self._incr(c.key, 1, c.ttl_s)
            elif c.kind == "concurrency":
                self._leases.setdefault(c.key, {})[member] = now_ms + lease_ms
            else:
                self._incr(c.key, tokens, c.ttl_s)
        return -1, 0

    async def settle(self, checks: list[Check], member: str, delta: int) -> None:
        for c in checks:
            if c.kind in _TOKEN_KINDS:
                if delta and c.key in self._counters:
                    value, expires = self._counters[c.key]
                    self._counters[c.key] = (max(0, value + delta), expires)
            elif c.kind == "concurrency":
                self._leases.get(c.key, {}).pop(member, None)

    def clear(self) -> None:
        self._counters.clear()
        self._leases.clear()


class RateLimiter:
    def __init__(
        self,
        redis: RedisClient,
        *,
        lease_s: int = 600,
        memory: MemoryLimitBackend | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis_client = redis
        self._redis = RedisLimitBackend(redis)
        self.memory = memory or MemoryLimitBackend(clock)
        self._lease_ms = lease_s * 1000
        self._clock = clock

    async def admit(self, scopes: list[ScopeLimits], *, member: str, tokens: int) -> Admission:
        """Admit one request or raise ``LimitExceededError``. Nothing is counted on failure."""
        now_ms = int(self._clock() * 1000)
        checks = build_checks(scopes, now_ms, self._redis_client)
        admission = Admission(member=member, est_tokens=tokens, checks=checks)
        if not checks:
            return admission
        try:
            index, retry = await self._redis.admit(checks, member, tokens, now_ms, self._lease_ms)
            admission.backend = "redis"
        except RedisError as exc:
            DEPENDENCY_ERRORS.labels(dependency="redis", operation="rate_limit_admit").inc()
            log.warning("rate_limit_redis_unavailable_using_local", error=type(exc).__name__)
            index, retry = await self.memory.admit(checks, member, tokens, now_ms, self._lease_ms)
            admission.backend = "memory"
        if index >= 0:
            raise LimitExceededError(checks[index], retry)
        return admission

    async def settle(self, admission: Admission, actual_tokens: int | None) -> None:
        """Release the concurrency lease and correct token counters to the actual usage."""
        if admission.settled or admission.backend == "none":
            return
        admission.settled = True
        delta = 0 if actual_tokens is None else actual_tokens - admission.est_tokens
        backend: LimitBackend = self._redis if admission.backend == "redis" else self.memory
        try:
            await backend.settle(admission.checks, admission.member, delta)
        except RedisError as exc:
            # The lease expires on its own (lease_s); token counters stay pre-charged.
            DEPENDENCY_ERRORS.labels(dependency="redis", operation="rate_limit_settle").inc()
            log.warning("rate_limit_settle_failed", error=type(exc).__name__)


def ceil_s(ms: int) -> int:
    return max(1, math.ceil(ms / 1000))

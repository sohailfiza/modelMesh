"""Distributed circuit breaker keyed by ``provider/model`` (LLD §5.2).

State lives in one Redis hash per key and every transition runs inside a single Lua script, so
gateway replicas agree on it. If Redis is unavailable the breaker keeps working per process with
the same algorithm (``MemoryBreakerBackend``), so a Redis outage never disables protection.

    CLOSED --(calls >= min_calls and failure rate >= threshold in the window)--> OPEN
    OPEN --(recovery timeout elapsed)--> HALF_OPEN (at most N concurrent probes)
    HALF_OPEN --(K successes)--> CLOSED
    HALF_OPEN --(any failure)--> OPEN (recovery timeout doubles, capped)

Only provider-health failures are recorded as failures (``ProviderError.trips_breaker``).
Calls that fail for client reasons release their probe without counting either way.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from redis.exceptions import RedisError

from app.core.redis import RedisClient
from app.core.settings import Settings
from app.observability.logging import get_logger
from app.observability.metrics import CIRCUIT_STATE, CIRCUIT_TRANSITIONS, DEPENDENCY_ERRORS

log = get_logger("modelmesh.reliability.breaker")


class BreakerState(StrEnum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


_STATE_GAUGE = {BreakerState.CLOSED: 0, BreakerState.HALF_OPEN: 1, BreakerState.OPEN: 2}
_BUCKETS = 6


@dataclass(frozen=True, slots=True)
class BreakerConfig:
    window_s: int = 60
    min_calls: int = 10
    failure_rate: float = 0.5
    recovery_s: float = 30.0
    max_recovery_s: float = 300.0
    half_open_max_probes: int = 3
    half_open_successes: int = 2

    @classmethod
    def from_settings(cls, s: Settings) -> BreakerConfig:
        return cls(
            window_s=s.breaker_window_s,
            min_calls=s.breaker_min_calls,
            failure_rate=s.breaker_failure_rate,
            recovery_s=s.breaker_recovery_s,
            max_recovery_s=s.breaker_max_recovery_s,
            half_open_max_probes=s.breaker_half_open_max_probes,
            half_open_successes=s.breaker_half_open_successes,
        )

    @property
    def bucket_ms(self) -> int:
        return max(1, self.window_s * 1000 // _BUCKETS)


@dataclass(frozen=True, slots=True)
class Transition:
    before: BreakerState
    after: BreakerState
    allowed: bool = True


class BreakerBackend(Protocol):
    async def run(self, key: str, op: str, now_ms: int) -> Transition: ...


# --- Redis backend -----------------------------------------------------------------------------

_LUA = """
local key = KEYS[1]
local op = ARGV[1]
local now = tonumber(ARGV[2])
local bucket_ms = tonumber(ARGV[3])
local nbuckets = tonumber(ARGV[4])
local min_calls = tonumber(ARGV[5])
local rate = tonumber(ARGV[6])
local base_rec = tonumber(ARGV[7])
local max_rec = tonumber(ARGV[8])
local max_probes = tonumber(ARGV[9])
local need_ok = tonumber(ARGV[10])
local ttl_ms = tonumber(ARGV[11])

local h = redis.call('HMGET', key, 'state', 'opened_until', 'recovery_ms',
                    'hs', 'probes', 'probes_at')
local state = h[1] or 'closed'
local opened_until = tonumber(h[2]) or 0
local rec = tonumber(h[3]) or base_rec
local hs = tonumber(h[4]) or 0
local probes = tonumber(h[5]) or 0
local probes_at = tonumber(h[6]) or 0
local before = state

local function clear_buckets()
  local fields = redis.call('HKEYS', key)
  for _, f in ipairs(fields) do
    if string.sub(f, 1, 2) == 'b:' then redis.call('HDEL', key, f) end
  end
end

local function trip(new_rec)
  state = 'open'
  redis.call('HSET', key, 'state', 'open', 'opened_until', now + new_rec,
             'recovery_ms', new_rec, 'hs', 0, 'probes', 0)
  clear_buckets()
end

if state == 'open' and now >= opened_until then
  state = 'half_open'; hs = 0; probes = 0
  redis.call('HSET', key, 'state', 'half_open', 'hs', 0, 'probes', 0)
end
if state == 'half_open' and probes > 0 and now - probes_at > rec then
  probes = 0
  redis.call('HSET', key, 'probes', 0)
end

local allowed = 1
if op == 'allow' then
  if state == 'open' then
    allowed = 0
  elseif state == 'half_open' then
    if probes >= max_probes then
      allowed = 0
    else
      redis.call('HSET', key, 'probes', probes + 1, 'probes_at', now)
    end
  end
elseif op == 'release' then
  if state == 'half_open' and probes > 0 then redis.call('HSET', key, 'probes', probes - 1) end
elseif op == 'ok' or op == 'fail' then
  local success = (op == 'ok')
  if state == 'half_open' then
    if probes > 0 then redis.call('HSET', key, 'probes', probes - 1) end
    if success then
      hs = hs + 1
      if hs >= need_ok then
        state = 'closed'
        redis.call('HSET', key, 'state', 'closed', 'hs', 0, 'probes', 0, 'recovery_ms', base_rec)
        clear_buckets()
      else
        redis.call('HSET', key, 'hs', hs)
      end
    else
      trip(math.min(rec * 2, max_rec))
    end
  elseif state == 'closed' then
    local idx = math.floor(now / bucket_ms)
    redis.call('HINCRBY', key, 'b:' .. idx .. (success and ':o' or ':f'), 1)
    local calls, fails = 0, 0
    local all = redis.call('HGETALL', key)
    for i = 1, #all, 2 do
      local f = all[i]
      if string.sub(f, 1, 2) == 'b:' then
        local b = tonumber(string.match(f, '^b:(%-?%d+):'))
        if b <= idx - nbuckets then
          redis.call('HDEL', key, f)
        else
          local v = tonumber(all[i + 1])
          calls = calls + v
          if string.sub(f, -2) == ':f' then fails = fails + v end
        end
      end
    end
    if (not success) and calls >= min_calls and fails / calls >= rate then trip(base_rec) end
  end
  -- results that arrive while OPEN (in-flight calls) are ignored
end
redis.call('PEXPIRE', key, ttl_ms)
return {before, state, allowed}
"""


class RedisBreakerBackend:
    def __init__(self, redis: RedisClient, config: BreakerConfig) -> None:
        self._redis = redis
        self._config = config
        self._script = redis.client.register_script(_LUA)
        # Keep state for a while after the longest recovery so timeouts can double.
        self._ttl_ms = int(max(config.max_recovery_s * 4, config.window_s * 2) * 1000)

    async def run(self, key: str, op: str, now_ms: int) -> Transition:
        c = self._config
        before, after, allowed = await self._script(
            keys=[self._redis.key("cb", key)],
            args=[
                op,
                now_ms,
                c.bucket_ms,
                _BUCKETS,
                c.min_calls,
                c.failure_rate,
                int(c.recovery_s * 1000),
                int(c.max_recovery_s * 1000),
                c.half_open_max_probes,
                c.half_open_successes,
                self._ttl_ms,
            ],
        )
        return Transition(
            BreakerState(before.decode()), BreakerState(after.decode()), bool(allowed)
        )


# --- In-process backend (same algorithm) ------------------------------------------------------


@dataclass
class _Entry:
    state: BreakerState = BreakerState.CLOSED
    opened_until: int = 0
    recovery_ms: int = 0
    half_successes: int = 0
    probes: int = 0
    probes_at: int = 0
    buckets: dict[int, list[int]] = field(default_factory=dict)  # idx -> [ok, fail]


class MemoryBreakerBackend:
    def __init__(self, config: BreakerConfig) -> None:
        self._config = config
        self._entries: dict[str, _Entry] = {}

    async def run(self, key: str, op: str, now_ms: int) -> Transition:
        c = self._config
        base_rec = int(c.recovery_s * 1000)
        e = self._entries.setdefault(key, _Entry(recovery_ms=base_rec))
        before = e.state

        def trip(new_rec: int) -> None:
            e.state = BreakerState.OPEN
            e.opened_until = now_ms + new_rec
            e.recovery_ms = new_rec
            e.half_successes = e.probes = 0
            e.buckets.clear()

        if e.state is BreakerState.OPEN and now_ms >= e.opened_until:
            e.state, e.half_successes, e.probes = BreakerState.HALF_OPEN, 0, 0
        if e.state is BreakerState.HALF_OPEN and e.probes and now_ms - e.probes_at > e.recovery_ms:
            e.probes = 0

        allowed = True
        if op == "allow":
            if e.state is BreakerState.OPEN:
                allowed = False
            elif e.state is BreakerState.HALF_OPEN:
                if e.probes >= c.half_open_max_probes:
                    allowed = False
                else:
                    e.probes += 1
                    e.probes_at = now_ms
        elif op == "release":
            if e.state is BreakerState.HALF_OPEN and e.probes:
                e.probes -= 1
        elif op in ("ok", "fail"):
            success = op == "ok"
            if e.state is BreakerState.HALF_OPEN:
                e.probes = max(0, e.probes - 1)
                if success:
                    e.half_successes += 1
                    if e.half_successes >= c.half_open_successes:
                        e.state, e.half_successes, e.probes = BreakerState.CLOSED, 0, 0
                        e.recovery_ms = base_rec
                        e.buckets.clear()
                else:
                    trip(min(e.recovery_ms * 2, int(c.max_recovery_s * 1000)))
            elif e.state is BreakerState.CLOSED:
                idx = now_ms // c.bucket_ms
                e.buckets.setdefault(idx, [0, 0])[0 if success else 1] += 1
                for old in [b for b in e.buckets if b <= idx - _BUCKETS]:
                    del e.buckets[old]
                calls = sum(ok + fail for ok, fail in e.buckets.values())
                fails = sum(fail for _, fail in e.buckets.values())
                if not success and calls >= c.min_calls and fails / calls >= c.failure_rate:
                    trip(base_rec)
        return Transition(before, e.state, allowed)


# --- Facade ------------------------------------------------------------------------------------


class CircuitBreaker:
    """Uses Redis when available and falls back to the in-process backend on Redis errors.

    ``is_open`` (used by the router) is served from a 1 s local mirror; ``allow`` and
    ``record_*`` always consult the backend so probes and counts stay exact.
    """

    MIRROR_TTL_S = 1.0

    def __init__(
        self,
        config: BreakerConfig,
        redis: RedisClient | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._redis_backend = RedisBreakerBackend(redis, config) if redis is not None else None
        self._memory_backend = MemoryBreakerBackend(config)
        self._clock = clock
        self._mirror: dict[str, tuple[float, BreakerState, int]] = {}

    async def _run(self, key: str, op: str) -> Transition:
        now_ms = int(self._clock() * 1000)
        transition: Transition
        if self._redis_backend is not None:
            try:
                transition = await self._redis_backend.run(key, op, now_ms)
            except RedisError as exc:
                DEPENDENCY_ERRORS.labels("redis", "circuit_breaker").inc()
                log.warning("breaker_redis_unavailable", key=key, error=type(exc).__name__)
                transition = await self._memory_backend.run(key, op, now_ms)
        else:
            transition = await self._memory_backend.run(key, op, now_ms)
        self._observe(key, transition)
        return transition

    def _observe(self, key: str, t: Transition) -> None:
        self._mirror[key] = (time.monotonic(), t.after, 0)
        CIRCUIT_STATE.labels(key=key).set(_STATE_GAUGE[t.after])
        if t.before is not t.after:
            CIRCUIT_TRANSITIONS.labels(key=key, from_state=t.before, to_state=t.after).inc()
            log.info("circuit_transition", key=key, before=t.before, after=t.after)

    async def state(self, key: str) -> BreakerState:
        hit = self._mirror.get(key)
        if hit and time.monotonic() - hit[0] < self.MIRROR_TTL_S:
            return hit[1]
        return (await self._run(key, "state")).after

    async def is_open(self, key: str) -> bool:
        return await self.state(key) is BreakerState.OPEN

    async def allow(self, key: str) -> bool:
        return (await self._run(key, "allow")).allowed

    async def record_success(self, key: str) -> None:
        await self._run(key, "ok")

    async def record_failure(self, key: str) -> None:
        await self._run(key, "fail")

    async def release(self, key: str) -> None:
        await self._run(key, "release")

    def clear_local_mirror(self) -> None:
        self._mirror.clear()

    def clear_local(self) -> None:
        """Forget all process-local state (tests)."""
        self._mirror.clear()
        self._memory_backend = MemoryBreakerBackend(self.config)

"""Budget reservation, settlement and release (ADR-0005, LLD §7.3).

Every applicable budget (organization, project, API key) has a Redis hash per period
``budget:{id}:{period_key}`` with integer micro-USD fields ``spent`` and ``reserved``, plus a
``seeded`` marker and one ``t:{threshold}`` marker per warning threshold already crossed.

1. ``reserve``  - before the first provider call, atomically across all budgets; denied when
   ``spent + reserved + estimate > limit`` on any *hard* budget.
2. ``adjust``   - on fallback to a pricier candidate, reserve the difference (can be denied).
3. ``settle``   - remove the reservation, add the actual cost, report thresholds crossed.
4. ``release``  - settle with zero cost (failure without billed usage).
5. ``reap``     - reservations past their TTL (crashed worker) are released by the maintenance
   loop and recorded as ``expired``.

A missing hash (new period, Redis restart) is seeded from ``SUM(usage_records.cost_usd)`` for the
period before the first reservation, and ``reconcile`` periodically resets ``spent`` to that sum
so Redis drift is bounded.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.redis import RedisClient
from app.database.models import BudgetAllocation, Organization, UsageRecord
from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS

log = get_logger("modelmesh.budgets")

_MICRO = Decimal(1_000_000)
_PERIOD_TTL_S = {"daily": 3 * 86_400, "monthly": 40 * 86_400, "total": 0}


def to_micro(amount: Decimal) -> int:
    """Round up: a reservation or charge is never smaller than the real amount."""
    return math.ceil(amount * _MICRO)


def from_micro(value: int) -> Decimal:
    return Decimal(value) / _MICRO


def period_key(period: str, now: datetime) -> str:
    if period == "daily":
        return "d" + now.strftime("%Y%m%d")
    if period == "monthly":
        return "m" + now.strftime("%Y%m")
    return "t"


def period_start(period: str, now: datetime) -> datetime | None:
    if period == "daily":
        return datetime(now.year, now.month, now.day, tzinfo=UTC)
    if period == "monthly":
        return datetime(now.year, now.month, 1, tzinfo=UTC)
    return None


@dataclass(frozen=True, slots=True)
class BudgetSpec:
    id: uuid.UUID
    organization_id: uuid.UUID
    scope_type: str
    scope_id: uuid.UUID
    period: str
    limit_usd: Decimal
    warn_thresholds: tuple[Decimal, ...]
    hard_limit: bool
    name: str | None = None

    @classmethod
    def from_row(cls, row: BudgetAllocation) -> BudgetSpec:
        return cls(
            id=row.id,
            organization_id=row.organization_id,
            scope_type=row.scope_type,
            scope_id=row.scope_id,
            period=row.period,
            limit_usd=row.limit_usd,
            warn_thresholds=tuple(sorted(Decimal(t) for t in row.warn_thresholds)),
            hard_limit=row.hard_limit,
            name=row.name,
        )

    @property
    def label(self) -> str:
        return self.name or f"{self.scope_type} {self.period}"


@dataclass(frozen=True, slots=True)
class TenantBudgets:
    budgets: tuple[BudgetSpec, ...] = ()
    fail_open: bool = False  # organizations.settings.budget_fail_open

    def applicable(
        self, *, organization_id: uuid.UUID, project_id: uuid.UUID, api_key_id: uuid.UUID | None
    ) -> list[BudgetSpec]:
        wanted = {("organization", organization_id), ("project", project_id)}
        if api_key_id is not None:
            wanted.add(("api_key", api_key_id))
        return [b for b in self.budgets if (b.scope_type, b.scope_id) in wanted]


class BudgetStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl = ttl_s
        self._cache: dict[uuid.UUID, tuple[float, TenantBudgets]] = {}

    async def get(self, org_id: uuid.UUID) -> TenantBudgets:
        hit = self._cache.get(org_id)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        async with self._sessionmaker() as session:
            rows = (
                await session.scalars(
                    select(BudgetAllocation).where(
                        BudgetAllocation.organization_id == org_id,
                        BudgetAllocation.enabled.is_(True),
                    )
                )
            ).all()
            settings = await session.scalar(
                select(Organization.settings).where(Organization.id == org_id)
            )
        value = TenantBudgets(
            tuple(BudgetSpec.from_row(r) for r in rows),
            fail_open=bool((settings or {}).get("budget_fail_open", False)),
        )
        self._cache[org_id] = (time.monotonic() + self._ttl, value)
        return value

    def invalidate(self, org_id: uuid.UUID | None = None) -> None:
        if org_id is None:
            self._cache.clear()
        else:
            self._cache.pop(org_id, None)


@dataclass(frozen=True, slots=True)
class BudgetWarning:
    budget: BudgetSpec
    used_ratio: Decimal


@dataclass(frozen=True, slots=True)
class ThresholdCrossing:
    budget: BudgetSpec
    period_key: str
    threshold: Decimal
    spent_usd: Decimal


@dataclass(slots=True)
class Reservation:
    request_id: uuid.UUID
    organization_id: uuid.UUID
    budgets: list[tuple[BudgetSpec, str]]  # (budget, period_key)
    amount_micro: int = 0
    estimated_cost: Decimal = Decimal(0)
    active: bool = False  # False: nothing reserved in Redis (no budgets, or degraded)
    degraded: bool = False  # Redis unavailable and the organization fails open
    warnings: list[BudgetWarning] = field(default_factory=list)
    status: str | None = None  # settled | released (set once finished)
    actual_cost: Decimal | None = None
    crossings: list[ThresholdCrossing] = field(default_factory=list)

    @property
    def budget_ids(self) -> list[uuid.UUID]:
        return [b.id for b, _ in self.budgets]


class BudgetExceededError(Exception):
    def __init__(self, budget: BudgetSpec, spent: Decimal, reserved: Decimal) -> None:
        self.budget = budget
        self.spent = spent
        self.reserved = reserved
        super().__init__(f"budget {budget.id} exhausted")


class BudgetUnavailableError(Exception):
    """Redis is down and a hard budget applies to an organization that fails closed."""


# --- Lua -----------------------------------------------------------------------------------

_RESERVE_LUA = """
local n = #KEYS - 2
local amount = tonumber(ARGV[1])
for i = 1, n do
  if redis.call('HEXISTS', KEYS[i], 'seeded') == 0 then return {-1, i} end
end
local state = {}
for i = 1, n do
  local limit = tonumber(ARGV[5 + (i - 1) * 2])
  local hard = ARGV[6 + (i - 1) * 2]
  local spent = tonumber(redis.call('HGET', KEYS[i], 'spent') or '0')
  local reserved = tonumber(redis.call('HGET', KEYS[i], 'reserved') or '0')
  state[i] = {spent, reserved}
  if hard == '1' and spent + reserved + amount > limit then
    return {0, i, spent, reserved}
  end
end
local out = {1, 0}
for i = 1, n do
  redis.call('HINCRBY', KEYS[i], 'reserved', amount)
  table.insert(out, state[i][1])
  table.insert(out, state[i][2])
end
redis.call('HSET', KEYS[n + 1], 'amount', amount, 'keys', table.concat(KEYS, ',', 1, n),
           'org', ARGV[4], 'bids', ARGV[5 + n * 2], 'est', amount)
redis.call('PEXPIREAT', KEYS[n + 1], tonumber(ARGV[3]) + 86400000)
redis.call('ZADD', KEYS[n + 2], tonumber(ARGV[3]), ARGV[2])
return out
"""

_ADJUST_LUA = """
local n = #KEYS - 1
local delta = tonumber(ARGV[1])
if redis.call('EXISTS', KEYS[n + 1]) == 0 then return {-2, 0} end
for i = 1, n do
  local limit = tonumber(ARGV[2 + (i - 1) * 2])
  local hard = ARGV[3 + (i - 1) * 2]
  local spent = tonumber(redis.call('HGET', KEYS[i], 'spent') or '0')
  local reserved = tonumber(redis.call('HGET', KEYS[i], 'reserved') or '0')
  if hard == '1' and spent + reserved + delta > limit then return {0, i} end
end
for i = 1, n do redis.call('HINCRBY', KEYS[i], 'reserved', delta) end
redis.call('HINCRBY', KEYS[n + 1], 'amount', delta)
redis.call('HINCRBY', KEYS[n + 1], 'est', delta)
return {1, 0}
"""

_SETTLE_LUA = """
local n = #KEYS - 2
local actual = tonumber(ARGV[1])
local amount = tonumber(redis.call('HGET', KEYS[n + 1], 'amount') or '-1')
local out = {0}
if amount >= 0 then out[1] = 1 end
for i = 1, n do
  if amount > 0 then
    local r = redis.call('HINCRBY', KEYS[i], 'reserved', -amount)
    if r < 0 then redis.call('HSET', KEYS[i], 'reserved', 0) end
  end
  if redis.call('HEXISTS', KEYS[i], 'seeded') == 1 then
    local spent = redis.call('HINCRBY', KEYS[i], 'spent', actual)
    local limit = tonumber(ARGV[3 + (i - 1) * 2])
    local thresholds = ARGV[4 + (i - 1) * 2]
    for t in string.gmatch(thresholds, '[^,]+') do
      if spent >= tonumber(t) * limit then
        if redis.call('HSETNX', KEYS[i], 't:' .. t, 1) == 1 then
          table.insert(out, i)
          table.insert(out, t)
          table.insert(out, spent)
        end
      end
    end
  end
end
redis.call('DEL', KEYS[n + 1])
redis.call('ZREM', KEYS[n + 2], ARGV[2])
return out
"""

_EXPIRE_LUA = """
local amount = redis.call('HGET', KEYS[1], 'amount')
redis.call('ZREM', KEYS[2], ARGV[1])
if not amount then return {0} end
local keys = redis.call('HGET', KEYS[1], 'keys') or ''
for k in string.gmatch(keys, '[^,]+') do
  local r = redis.call('HINCRBY', k, 'reserved', -tonumber(amount))
  if r < 0 then redis.call('HSET', k, 'reserved', 0) end
end
local org = redis.call('HGET', KEYS[1], 'org')
local bids = redis.call('HGET', KEYS[1], 'bids')
local est = redis.call('HGET', KEYS[1], 'est')
redis.call('DEL', KEYS[1])
return {1, est, org, bids}
"""

_SEED_LUA = """
if redis.call('HSETNX', KEYS[1], 'seeded', 1) == 1 then
  redis.call('HSET', KEYS[1], 'spent', ARGV[1])
  if tonumber(ARGV[2]) > 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
  return 1
end
return 0
"""

_RECONCILE_LUA = """
local existed = redis.call('HEXISTS', KEYS[1], 'seeded')
redis.call('HSET', KEYS[1], 'spent', ARGV[1], 'seeded', 1)
if existed == 0 and tonumber(ARGV[2]) > 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
return existed
"""


@dataclass(frozen=True, slots=True)
class ExpiredReservation:
    request_id: uuid.UUID
    organization_id: uuid.UUID
    budget_ids: list[uuid.UUID]
    estimated_cost: Decimal


class BudgetManager:
    def __init__(
        self,
        redis: RedisClient,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._sessionmaker = sessionmaker
        self._clock = clock
        c = redis.client
        self._reserve = c.register_script(_RESERVE_LUA)
        self._adjust = c.register_script(_ADJUST_LUA)
        self._settle = c.register_script(_SETTLE_LUA)
        self._expire = c.register_script(_EXPIRE_LUA)
        self._seed = c.register_script(_SEED_LUA)
        self._reconcile = c.register_script(_RECONCILE_LUA)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=UTC)

    def budget_key(self, budget_id: uuid.UUID, pkey: str) -> str:
        return self._redis.key("budget", str(budget_id), pkey)

    def _resv_key(self, request_id: uuid.UUID) -> str:
        return self._redis.key("resv", str(request_id))

    @property
    def _exp_key(self) -> str:
        return self._redis.key("resv", "exp")

    # --- reserve ----------------------------------------------------------------------------

    async def reserve(
        self,
        *,
        request_id: uuid.UUID,
        organization_id: uuid.UUID,
        budgets: list[BudgetSpec],
        amount: Decimal,
        ttl_s: float,
        fail_open: bool,
    ) -> Reservation:
        now = self.now()
        resv = Reservation(
            request_id, organization_id, [(b, period_key(b.period, now)) for b in budgets]
        )
        if not budgets:
            return resv
        micro = to_micro(amount)
        keys = [self.budget_key(b.id, pk) for b, pk in resv.budgets]
        args: list[str | int] = [
            micro,
            str(request_id),
            int((self._clock() + ttl_s) * 1000),
            str(organization_id),
        ]
        for b in budgets:
            args += [to_micro(b.limit_usd), "1" if b.hard_limit else "0"]
        args.append(",".join(str(b.id) for b in budgets))
        try:
            for _ in range(3):
                out = await self._reserve(
                    keys=[*keys, self._resv_key(request_id), self._exp_key], args=args
                )
                if int(out[0]) != -1:
                    break
                missing = resv.budgets[int(out[1]) - 1]
                await self._seed_budget(missing[0], missing[1], now)
            else:  # pragma: no cover - seeding is idempotent; only reachable under key churn
                raise RedisError("budget seeding did not converge")
        except RedisError as exc:
            DEPENDENCY_ERRORS.labels(dependency="redis", operation="budget_reserve").inc()
            if any(b.hard_limit for b in budgets) and not fail_open:
                log.error("budget_redis_unavailable_fail_closed", error=type(exc).__name__)
                raise BudgetUnavailableError from exc
            log.warning("budget_redis_unavailable_fail_open", error=type(exc).__name__)
            resv.degraded = True
            return resv
        if int(out[0]) == 0:
            budget = resv.budgets[int(out[1]) - 1][0]
            raise BudgetExceededError(budget, from_micro(int(out[2])), from_micro(int(out[3])))
        resv.active = True
        resv.amount_micro = micro
        resv.estimated_cost = amount
        for i, (b, _) in enumerate(resv.budgets):
            spent = int(out[2 + i * 2])
            ratio = Decimal(spent) / Decimal(to_micro(b.limit_usd))
            if b.warn_thresholds and ratio >= b.warn_thresholds[0]:
                resv.warnings.append(BudgetWarning(b, ratio.quantize(Decimal("0.001"))))
        return resv

    async def _seed_budget(self, budget: BudgetSpec, pkey: str, now: datetime) -> None:
        spent = await self.spent_from_db(budget, now)
        await self._seed(
            keys=[self.budget_key(budget.id, pkey)],
            args=[to_micro(spent), _PERIOD_TTL_S[budget.period]],
        )

    async def spent_from_db(self, budget: BudgetSpec, now: datetime) -> Decimal:
        stmt = select(func.coalesce(func.sum(UsageRecord.cost_usd), 0)).where(
            UsageRecord.organization_id == budget.organization_id
        )
        if budget.scope_type == "project":
            stmt = stmt.where(UsageRecord.project_id == budget.scope_id)
        elif budget.scope_type == "api_key":
            stmt = stmt.where(UsageRecord.api_key_id == budget.scope_id)
        start = period_start(budget.period, now)
        if start is not None:
            stmt = stmt.where(UsageRecord.created_at >= start)
        async with self._sessionmaker() as session:
            return Decimal(await session.scalar(stmt) or 0)

    # --- adjust / settle --------------------------------------------------------------------

    async def adjust(self, resv: Reservation, amount: Decimal) -> bool:
        """Raise the reservation to ``amount`` if it is larger (never shrinks before settlement:
        a failed attempt may already have been billed). Returns False if a hard budget would be
        exceeded; the existing reservation then stays in place."""
        if not resv.active:
            return True
        micro = to_micro(amount)
        delta = micro - resv.amount_micro
        if delta <= 0:
            return True
        keys = [self.budget_key(b.id, pk) for b, pk in resv.budgets]
        args: list[str | int] = [delta]
        for b, _ in resv.budgets:
            args += [to_micro(b.limit_usd), "1" if b.hard_limit else "0"]
        try:
            out = await self._adjust(keys=[*keys, self._resv_key(resv.request_id)], args=args)
        except RedisError:
            DEPENDENCY_ERRORS.labels(dependency="redis", operation="budget_adjust").inc()
            return False
        if int(out[0]) != 1:
            return False
        resv.amount_micro = micro
        resv.estimated_cost = amount
        return True

    async def settle(self, resv: Reservation, actual: Decimal | None) -> None:
        """Finish the reservation: release the reserved amount and charge ``actual``.
        ``None`` or zero means nothing was billed (status ``released``)."""
        if resv.status is not None:
            return
        cost = actual or Decimal(0)
        resv.status = "settled" if cost > 0 else "released"
        resv.actual_cost = cost
        if not resv.active:
            return
        keys = [self.budget_key(b.id, pk) for b, pk in resv.budgets]
        args: list[str | int] = [to_micro(cost), str(resv.request_id)]
        for b, _ in resv.budgets:
            args += [to_micro(b.limit_usd), ",".join(str(t) for t in b.warn_thresholds)]
        try:
            out = await self._settle(
                keys=[*keys, self._resv_key(resv.request_id), self._exp_key], args=args
            )
        except RedisError as exc:
            # The reaper releases the reservation after its TTL; reconcile fixes `spent`.
            DEPENDENCY_ERRORS.labels(dependency="redis", operation="budget_settle").inc()
            log.error(
                "budget_settle_failed", request_id=str(resv.request_id), error=type(exc).__name__
            )
            return
        for j in range(1, len(out), 3):
            budget, pkey = resv.budgets[int(out[j]) - 1]
            threshold = out[j + 1]
            resv.crossings.append(
                ThresholdCrossing(
                    budget,
                    pkey,
                    Decimal(threshold.decode() if isinstance(threshold, bytes) else threshold),
                    from_micro(int(out[j + 2])),
                )
            )

    # --- maintenance ------------------------------------------------------------------------

    async def reap(self, limit: int = 200) -> list[ExpiredReservation]:
        now_ms = int(self._clock() * 1000)
        members = await self._redis.client.zrangebyscore(
            self._exp_key, "-inf", now_ms, start=0, num=limit
        )
        expired: list[ExpiredReservation] = []
        for raw in members:
            member = raw.decode() if isinstance(raw, bytes) else str(raw)
            request_id = uuid.UUID(member)
            out = await self._expire(
                keys=[self._resv_key(request_id), self._exp_key], args=[member]
            )
            if int(out[0]) != 1:
                continue
            org, bids = (v.decode() if isinstance(v, bytes) else v for v in (out[2], out[3]))
            expired.append(
                ExpiredReservation(
                    request_id,
                    uuid.UUID(org),
                    [uuid.UUID(b) for b in bids.split(",") if b],
                    from_micro(int(out[1])),
                )
            )
        return expired

    async def reconcile(self, budget: BudgetSpec) -> Decimal:
        now = self.now()
        spent = await self.spent_from_db(budget, now)
        await self._reconcile(
            keys=[self.budget_key(budget.id, period_key(budget.period, now))],
            args=[to_micro(spent), _PERIOD_TTL_S[budget.period]],
        )
        return spent

    async def live_state(self, budget: BudgetSpec) -> tuple[Decimal, Decimal] | None:
        """(spent, reserved) for the current period from Redis, or None if not seeded."""
        key = self.budget_key(budget.id, period_key(budget.period, self.now()))
        values = await self._redis.client.hmget(key, ["spent", "reserved", "seeded"])
        if values[2] is None:
            return None
        return from_micro(int(values[0] or 0)), from_micro(int(values[1] or 0))

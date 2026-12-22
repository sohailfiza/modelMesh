from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.budgets.manager import (
    BudgetExceededError,
    BudgetSpec,
    Reservation,
    TenantBudgets,
    from_micro,
    period_key,
    period_start,
    to_micro,
)
from app.core.errors import ServiceUnavailableError
from app.gateway.admission import BudgetSession
from app.routing.types import Candidate
from tests.unit.routing.helpers import model

ORG, PROJECT, KEY = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
NOW = datetime(2026, 12, 22, 15, 30, tzinfo=UTC)


def spec(scope: str = "project", scope_id: uuid.UUID = PROJECT, *, hard: bool = True) -> BudgetSpec:
    return BudgetSpec(
        id=uuid.uuid4(),
        organization_id=ORG,
        scope_type=scope,
        scope_id=scope_id,
        period="monthly",
        limit_usd=Decimal("10"),
        warn_thresholds=(Decimal("0.5"), Decimal("0.8")),
        hard_limit=hard,
    )


def test_micro_usd_rounds_up() -> None:
    assert to_micro(Decimal("0.0000001")) == 1
    assert to_micro(Decimal("1.5")) == 1_500_000
    assert from_micro(1_500_000) == Decimal("1.5")


def test_period_keys_and_starts() -> None:
    assert period_key("daily", NOW) == "d20261222"
    assert period_key("monthly", NOW) == "m202612"
    assert period_key("total", NOW) == "t"
    assert period_start("daily", NOW) == datetime(2026, 12, 22, tzinfo=UTC)
    assert period_start("monthly", NOW) == datetime(2026, 12, 1, tzinfo=UTC)
    assert period_start("total", NOW) is None


def test_applicable_budgets_match_scope() -> None:
    org_b, proj_b, key_b = spec("organization", ORG), spec(), spec("api_key", KEY)
    other = spec("project", uuid.uuid4())
    tenant = TenantBudgets((org_b, proj_b, key_b, other))
    got = tenant.applicable(organization_id=ORG, project_id=PROJECT, api_key_id=KEY)
    assert {b.id for b in got} == {org_b.id, proj_b.id, key_b.id}
    no_key = tenant.applicable(organization_id=ORG, project_id=PROJECT, api_key_id=None)
    assert key_b.id not in {b.id for b in no_key}


class FakeManager:
    def __init__(self, *, deny: bool = False, unavailable: bool = False) -> None:
        self.deny = deny
        self.unavailable = unavailable
        self.reserved: list[Decimal] = []
        self.adjusted: list[Decimal] = []

    async def reserve(self, **kw: Any) -> Reservation:
        from app.budgets.manager import BudgetUnavailableError

        if self.unavailable:
            raise BudgetUnavailableError
        if self.deny:
            raise BudgetExceededError(kw["budgets"][0], Decimal(9), Decimal(0))
        self.reserved.append(kw["amount"])
        return Reservation(kw["request_id"], ORG, [], active=True)

    async def adjust(self, resv: Reservation, amount: Decimal) -> bool:
        self.adjusted.append(amount)
        return True


def session(manager: FakeManager, budgets: list[BudgetSpec]) -> BudgetSession:
    return BudgetSession(
        manager=manager,  # type: ignore[arg-type]
        request_id=uuid.uuid4(),
        organization_id=ORG,
        budgets=budgets,
        fail_open=False,
        est_input_tokens=1000,
        ttl_s=60,
    )


def cand(ref: str, price: tuple[str, str] | None = ("1", "2")) -> Candidate:
    return Candidate(model(ref, price=price), max_output_tokens=500)


async def test_no_budgets_admits_without_reserving() -> None:
    m = FakeManager()
    assert await session(m, []).admit(cand("a/x"))
    assert m.reserved == []


async def test_first_candidate_reserves_worst_case_then_fallback_adjusts() -> None:
    m = FakeManager()
    s = session(m, [spec()])
    assert await s.admit(cand("a/x"))
    # 1000 input tokens at $1/M + 500 output tokens at $2/M
    assert m.reserved == [Decimal("0.002")]
    assert await s.admit(cand("b/y", ("3", "6")))
    assert m.adjusted == [Decimal("0.006")]


async def test_unpriced_model_is_refused_under_a_hard_budget() -> None:
    m = FakeManager()
    assert not await session(m, [spec()]).admit(cand("a/x", None))
    assert await session(m, [spec(hard=False)]).admit(cand("a/x", None))


async def test_denial_is_recorded_and_skips_candidate() -> None:
    s = session(FakeManager(deny=True), [spec()])
    assert not await s.admit(cand("a/x"))
    assert len(s.denied) == 1


async def test_redis_unavailable_with_hard_budget_is_503() -> None:
    s = session(FakeManager(unavailable=True), [spec()])
    with pytest.raises(ServiceUnavailableError) as exc:
        await s.admit(cand("a/x"))
    assert exc.value.code == "budget_unavailable"

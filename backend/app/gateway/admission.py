"""Admission control for gateway requests: rate limits and budget reservations.

Order per request (after routing, before the first provider call):

1. ``admit_limits`` - one atomic check over every applicable scope; pre-charges TPM and token
   counters with ``estimated input + max output`` and takes a concurrency lease.
2. ``BudgetSession.admit`` - called by the executor before each candidate. The first call
   reserves the candidate's worst-case cost; a later (fallback) call raises the reservation if
   the new candidate is pricier. A candidate that would exceed a hard budget is skipped, so a
   cheaper fallback can still serve the request.
3. ``finish`` - settles both with actual usage (or releases them when nothing was billed).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from app.billing.pricing import estimate_max_cost
from app.budgets.manager import (
    BudgetExceededError,
    BudgetManager,
    BudgetSpec,
    BudgetStore,
    BudgetUnavailableError,
    Reservation,
)
from app.core.errors import RateLimitError, ServiceUnavailableError
from app.core.settings import Settings
from app.observability.metrics import BUDGET_REJECTIONS, RATE_LIMIT_REJECTIONS
from app.rate_limiting.limiter import Admission, LimitExceededError, RateLimiter
from app.rate_limiting.policies import LimitStore
from app.routing.types import Candidate
from app.tenants.principals import ApiKeyPrincipal

_LIMIT_CODES = {
    "rpm": "rpm_exceeded",
    "tpm": "tpm_exceeded",
    "concurrency": "concurrency_exceeded",
    "daily_tokens": "daily_tokens_exceeded",
    "monthly_tokens": "monthly_tokens_exceeded",
}


def limit_error(exc: LimitExceededError) -> RateLimitError:
    label = exc.kind.replace("_", " ")
    if exc.oversize:
        return RateLimitError(
            f"The request's token estimate is larger than the {exc.scope_type} {label} limit "
            f"({exc.limit}). Lower max_tokens or shorten the prompt.",
            code=_LIMIT_CODES[exc.kind],
        )
    return RateLimitError(
        f"The {exc.scope_type} {label} limit ({exc.limit}) has been reached.",
        code=_LIMIT_CODES[exc.kind],
        retry_after_s=exc.retry_after_s,
    )


@dataclass(slots=True)
class BudgetSession:
    manager: BudgetManager
    request_id: uuid.UUID
    organization_id: uuid.UUID
    budgets: list[BudgetSpec]
    fail_open: bool
    est_input_tokens: int
    ttl_s: float
    reservation: Reservation | None = None
    denied: list[BudgetExceededError] = field(default_factory=list)

    @property
    def has_hard_budget(self) -> bool:
        return any(b.hard_limit for b in self.budgets)

    async def admit(self, cand: Candidate) -> bool:
        if not self.budgets:
            return True
        price = cand.model.price
        if price is None:
            # Without a price the cost cannot be bounded, so a hard budget cannot be enforced.
            return not self.has_hard_budget
        amount = estimate_max_cost(
            price, input_tokens=self.est_input_tokens, max_output_tokens=cand.max_output_tokens
        )
        if self.reservation is None:
            try:
                self.reservation = await self.manager.reserve(
                    request_id=self.request_id,
                    organization_id=self.organization_id,
                    budgets=self.budgets,
                    amount=amount,
                    ttl_s=self.ttl_s,
                    fail_open=self.fail_open,
                )
            except BudgetExceededError as exc:
                self.denied.append(exc)
                BUDGET_REJECTIONS.labels(
                    scope=exc.budget.scope_type, period=exc.budget.period
                ).inc()
                return False
            except BudgetUnavailableError as exc:
                raise ServiceUnavailableError(
                    "Budget enforcement is unavailable, and this organization requires it.",
                    code="budget_unavailable",
                    retry_after_s=5,
                ) from exc
            return True
        ok = await self.manager.adjust(self.reservation, amount)
        if not ok:
            BUDGET_REJECTIONS.labels(scope="fallback", period="any").inc()
        return ok

    def warning_header(self) -> str | None:
        if self.reservation is None or not self.reservation.warnings:
            return None
        return ", ".join(
            f"{w.budget.scope_type}/{w.budget.period} used={w.used_ratio}"
            for w in self.reservation.warnings
        )

    async def finish(self, actual_cost: Decimal | None) -> None:
        if self.reservation is not None:
            await self.manager.settle(self.reservation, actual_cost)


class AdmissionControl:
    def __init__(
        self,
        *,
        settings: Settings,
        limiter: RateLimiter,
        limits: LimitStore,
        budgets: BudgetManager,
        budget_store: BudgetStore,
    ) -> None:
        self._settings = settings
        self.limiter = limiter
        self.limits = limits
        self.budgets = budgets
        self.budget_store = budget_store

    async def admit_limits(
        self, principal: ApiKeyPrincipal, *, end_user: str | None, member: str, tokens: int
    ) -> Admission:
        if not self._settings.rate_limits_enabled:
            return Admission(member=member, est_tokens=tokens)
        tenant = await self.limits.get(principal.organization_id)
        scopes = tenant.scopes_for(
            organization_id=principal.organization_id,
            project_id=principal.project_id,
            api_key_id=principal.api_key_id,
            end_user=end_user,
        )
        try:
            return await self.limiter.admit(scopes, member=member, tokens=tokens)
        except LimitExceededError as exc:
            RATE_LIMIT_REJECTIONS.labels(scope=exc.scope_type, limit=exc.kind).inc()
            raise limit_error(exc) from exc

    async def budget_session(
        self,
        principal: ApiKeyPrincipal,
        *,
        request_id: uuid.UUID,
        est_input_tokens: int,
        deadline_s: float,
    ) -> BudgetSession:
        tenant = await self.budget_store.get(principal.organization_id)
        return BudgetSession(
            manager=self.budgets,
            request_id=request_id,
            organization_id=principal.organization_id,
            budgets=tenant.applicable(
                organization_id=principal.organization_id,
                project_id=principal.project_id,
                api_key_id=principal.api_key_id,
            ),
            fail_open=tenant.fail_open,
            est_input_tokens=est_input_tokens,
            ttl_s=deadline_s + self._settings.budget_reservation_grace_s,
        )

    def invalidate(self, org_id: uuid.UUID | None = None) -> None:
        self.limits.invalidate(org_id)
        self.budget_store.invalidate(org_id)

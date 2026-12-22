from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Money = Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=10)]
Threshold = Annotated[Decimal, Field(gt=0, le=1, max_digits=4, decimal_places=3)]


def _thresholds(v: list[Decimal]) -> list[Decimal]:
    if len(set(v)) != len(v):
        raise ValueError("warn_thresholds must be unique")
    return sorted(v)


class BudgetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    scope_type: Literal["organization", "project", "api_key"]
    scope_id: uuid.UUID | None = None  # omitted for scope_type=organization
    period: Literal["daily", "monthly", "total"]
    limit_usd: Money
    warn_thresholds: list[Threshold] = Field(
        default_factory=lambda: [Decimal("0.5"), Decimal("0.8"), Decimal("0.9")], max_length=10
    )
    hard_limit: bool = True
    enabled: bool = True

    _check_thresholds = field_validator("warn_thresholds")(_thresholds)


class BudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    limit_usd: Money | None = None
    warn_thresholds: list[Threshold] | None = Field(default=None, max_length=10)
    hard_limit: bool | None = None
    enabled: bool | None = None

    @field_validator("warn_thresholds")
    @classmethod
    def _check(cls, v: list[Decimal] | None) -> list[Decimal] | None:
        return None if v is None else _thresholds(v)


class BudgetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    name: str | None
    scope_type: str
    scope_id: uuid.UUID
    period: str
    limit_usd: Decimal
    warn_thresholds: list[Decimal]
    hard_limit: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime


class BudgetAlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    period_key: str
    threshold: Decimal
    spent_at_crossing: Decimal
    created_at: datetime


class BudgetStatus(BaseModel):
    budget: BudgetOut
    period_key: str
    period_start: datetime | None
    spent_usd: Decimal
    reserved_usd: Decimal | None  # None when live state (Redis) is unavailable
    remaining_usd: Decimal
    used_ratio: Decimal
    source: Literal["redis", "database"]
    alerts: list[BudgetAlertOut]

"""Usage accounting, rate-limit policies and budgets (DATABASE_DESIGN §3.4-3.5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    Computed,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt, Timestamps, UUIDPrimaryKey

Money = Numeric(20, 10)
USAGE_SOURCES = ("provider", "estimated")
LIMIT_SCOPES = ("global", "organization", "project", "api_key", "end_user")
BUDGET_SCOPES = ("organization", "project", "api_key")
BUDGET_PERIODS = ("daily", "monthly", "total")
RESERVATION_STATUSES = ("settled", "released", "expired")


class UsageRecord(UUIDPrimaryKey, CreatedAt, Base):
    """One billed (or possibly billed) provider call. A request with a fallback after a billed
    failure has several rows; ``requests.cost_usd`` is their sum."""

    __tablename__ = "usage_records"
    __table_args__ = (
        CheckConstraint(f"usage_source IN {USAGE_SOURCES!r}", name="usage_source_valid"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND cached_input_tokens >= 0 "
            "AND cache_write_tokens >= 0",
            name="tokens_non_negative",
        ),
        Index("ix_usage_records_org_created", "organization_id", "created_at"),
        Index(
            "ix_usage_records_org_project_created", "organization_id", "project_id", "created_at"
        ),
        Index("ix_usage_records_model_created", "model_id", "created_at"),
        Index("ix_usage_records_request_id", "request_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("request_attempts.id", ondelete="SET NULL")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL")
    )
    provider: Mapped[str] = mapped_column(String(63))
    model_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("models.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(16), server_default=text("'gateway'"))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cache_write_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    total_tokens: Mapped[int] = mapped_column(
        Integer, Computed("input_tokens + output_tokens", persisted=True)
    )
    usage_source: Mapped[str] = mapped_column(String(16))
    pricing_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_pricing.id", ondelete="RESTRICT")
    )
    cost_usd: Mapped[Decimal | None] = mapped_column(Money)
    original_cost_usd: Mapped[Decimal | None] = mapped_column(Money)
    recalculated_at: Mapped[datetime | None]
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'USD'"))


class LimitPolicy(UUIDPrimaryKey, Timestamps, Base):
    """Rate and token limits for one scope. NULL limit columns mean unlimited.

    ``global`` rows have no organization. ``end_user`` rows have no ``scope_id``: they are the
    per-end-user default inside the organization (each end user gets its own counters).
    """

    __tablename__ = "limit_policies"
    __table_args__ = (
        CheckConstraint(f"scope_type IN {LIMIT_SCOPES!r}", name="scope_type_valid"),
        CheckConstraint(
            "(scope_type = 'global' AND organization_id IS NULL AND scope_id IS NULL) OR "
            "(scope_type = 'end_user' AND organization_id IS NOT NULL AND scope_id IS NULL) OR "
            "(scope_type IN ('organization','project','api_key') AND organization_id IS NOT NULL "
            "AND scope_id IS NOT NULL)",
            name="scope_shape",
        ),
        CheckConstraint(
            "coalesce(rpm, 1) > 0 AND coalesce(tpm, 1) > 0 AND coalesce(max_concurrent, 1) > 0 "
            "AND coalesce(daily_tokens, 1) > 0 AND coalesce(monthly_tokens, 1) > 0",
            name="limits_positive",
        ),
        Index(
            "uq_limit_policies_scope",
            "organization_id",
            "scope_type",
            "scope_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[uuid.UUID | None]
    rpm: Mapped[int | None] = mapped_column(Integer)
    tpm: Mapped[int | None] = mapped_column(Integer)
    max_concurrent: Mapped[int | None] = mapped_column(Integer)
    daily_tokens: Mapped[int | None] = mapped_column(Integer)
    monthly_tokens: Mapped[int | None] = mapped_column(Integer)


class BudgetAllocation(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "budget_allocations"
    __table_args__ = (
        CheckConstraint(f"scope_type IN {BUDGET_SCOPES!r}", name="scope_type_valid"),
        CheckConstraint(f"period IN {BUDGET_PERIODS!r}", name="period_valid"),
        CheckConstraint("limit_usd > 0", name="limit_positive"),
        Index(
            "uq_budget_allocations_scope_period", "scope_type", "scope_id", "period", unique=True
        ),
        Index("ix_budget_allocations_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    name: Mapped[str | None] = mapped_column(String(200))
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[uuid.UUID]
    period: Mapped[str] = mapped_column(String(16))
    limit_usd: Mapped[Decimal] = mapped_column(Money)
    warn_thresholds: Mapped[list[Decimal]] = mapped_column(
        ARRAY(Numeric(4, 3)), server_default=text("'{0.5,0.8,0.9}'")
    )
    hard_limit: Mapped[bool] = mapped_column(server_default=text("true"))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))


class BudgetReservation(CreatedAt, Base):
    """Outcome of one reservation. Written at settlement (or by the reaper on expiry); a live
    reservation exists only in Redis (ADR-0005)."""

    __tablename__ = "budget_reservations"
    __table_args__ = (
        CheckConstraint(f"status IN {RESERVATION_STATUSES!r}", name="status_valid"),
        Index("ix_budget_reservations_org_created", "organization_id", "created_at"),
        Index("ix_budget_reservations_request_id", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, sort_order=-100)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    request_id: Mapped[uuid.UUID]
    budget_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid))
    estimated_cost: Mapped[Decimal] = mapped_column(Money)
    actual_cost: Mapped[Decimal | None] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(16))
    settled_at: Mapped[datetime | None]


class BudgetAlert(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "budget_alerts"
    __table_args__ = (
        Index("uq_budget_alerts_threshold", "budget_id", "period_key", "threshold", unique=True),
        Index("ix_budget_alerts_org_created", "organization_id", "created_at"),
    )

    budget_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("budget_allocations.id", ondelete="CASCADE")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    period_key: Mapped[str] = mapped_column(String(16))
    threshold: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    spent_at_crossing: Mapped[Decimal] = mapped_column(Money)

"""Tenant access policies and routing policies."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, Timestamps, UUIDPrimaryKey

STRATEGIES = (
    "explicit",
    "priority",
    "lowest_cost",
    "lowest_latency",
    "availability",
    "capability",
    "weighted",
)
_ALIAS_CHECK = r"name ~ '^[a-z0-9][a-z0-9_-]{0,62}$'"


class AccessPolicy(UUIDPrimaryKey, Timestamps, Base):
    """Which providers/models a tenant may use. ``project_id`` NULL = org-wide row."""

    __tablename__ = "access_policies"
    __table_args__ = (
        Index(
            "uq_access_policies_scope",
            "organization_id",
            "project_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            "max_cost_per_request_usd IS NULL OR max_cost_per_request_usd > 0",
            name="max_cost_positive",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    allowed_providers: Mapped[list[str] | None] = mapped_column(ARRAY(Text))  # NULL = all
    denied_providers: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    allowed_models: Mapped[list[str] | None] = mapped_column(ARRAY(Text))  # NULL = all
    denied_models: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    allow_cross_provider_fallback: Mapped[bool] = mapped_column(server_default=text("true"))
    max_cost_per_request_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))


class RoutingPolicy(UUIDPrimaryKey, Timestamps, Base):
    """A named routing alias. ``organization_id`` NULL = platform default."""

    __tablename__ = "routing_policies"
    __table_args__ = (
        Index(
            "uq_routing_policies_scope_name",
            "organization_id",
            "project_id",
            "name",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(f"strategy IN {STRATEGIES!r}", name="strategy_valid"),
        CheckConstraint(_ALIAS_CHECK, name="name_format"),
        CheckConstraint(
            "project_id IS NULL OR organization_id IS NOT NULL", name="project_needs_org"
        ),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(63))
    description: Mapped[str | None] = mapped_column(String(500))
    strategy: Mapped[str] = mapped_column(String(32))
    # [{"model": "openai/gpt-4o-mini", "priority": 10, "weight": 50, "timeout_s": 30}]
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    constraints: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    fallback: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    retry: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    allow_client_override: Mapped[bool] = mapped_column(server_default=text("false"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))

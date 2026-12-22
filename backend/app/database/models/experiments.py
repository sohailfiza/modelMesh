"""A/B experiments on live gateway traffic, their variants and the recorded assignment of each
enrolled request (DATABASE_DESIGN §3.8, LLD §11). Also user feedback on requests."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt, Timestamps, UUIDPrimaryKey

EXPERIMENT_STATUSES = ("draft", "running", "paused", "completed")
ASSIGNMENT_UNITS = ("request", "end_user", "api_key")
EXPERIMENT_METRICS = ("error_rate", "latency_ms", "cost_usd", "feedback_score")


class Experiment(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "experiments"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        CheckConstraint(f"status IN {EXPERIMENT_STATUSES!r}", name="status_valid"),
        CheckConstraint(f"assignment_unit IN {ASSIGNMENT_UNITS!r}", name="unit_valid"),
        CheckConstraint(f"primary_metric IN {EXPERIMENT_METRICS!r}", name="metric_valid"),
        CheckConstraint("alpha > 0 AND alpha < 0.5", name="alpha_valid"),
        CheckConstraint("min_samples_per_variant >= 1", name="min_samples_valid"),
        CheckConstraint(
            "match_model IS NOT NULL OR match_prompt IS NOT NULL", name="match_not_empty"
        ),
        Index("ix_experiments_org", "organization_id"),
        # One running experiment per traffic slice: two would compete for the same requests.
        Index(
            "uq_experiments_running_match",
            "project_id",
            "match_key",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    hypothesis: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), server_default=text("'draft'"))
    assignment_unit: Mapped[str] = mapped_column(String(16))
    # Eligible requests: those whose requested ``model`` equals match_model and/or that use the
    # prompt named match_prompt. match_key is the canonical form, for the uniqueness index.
    match_model: Mapped[str | None] = mapped_column(String(256))
    match_prompt: Mapped[str | None] = mapped_column(String(128))
    match_key: Mapped[str] = mapped_column(String(400))
    primary_metric: Mapped[str] = mapped_column(String(32))
    min_samples_per_variant: Mapped[int] = mapped_column(Integer, server_default=text("200"))
    alpha: Mapped[Decimal] = mapped_column(Numeric(4, 3), server_default=text("0.05"))
    starts_at: Mapped[datetime | None]
    ends_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class ExperimentVariant(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "experiment_variants"
    __table_args__ = (
        UniqueConstraint("experiment_id", "name"),
        UniqueConstraint("experiment_id", "ordinal"),
        CheckConstraint("weight >= 0 AND weight <= 10000", name="weight_valid"),
        Index("ix_experiment_variants_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("experiments.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column(Integer)  # 0 = control
    weight: Mapped[int] = mapped_column(Integer)  # basis points; variants sum to 10000
    model: Mapped[str | None] = mapped_column(String(256))  # None = keep the requested model
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prompt_versions.id")  # NO ACTION: see DATABASE_DESIGN §3.6
    )


class ExperimentAssignment(CreatedAt, Base):
    __tablename__ = "experiment_assignments"
    __table_args__ = (
        Index("ix_experiment_assignments_variant", "experiment_id", "variant_id", "created_at"),
        Index("ix_experiment_assignments_org", "organization_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("experiments.id", ondelete="CASCADE")
    )
    variant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("experiment_variants.id", ondelete="CASCADE")
    )
    unit_id: Mapped[str] = mapped_column(String(256))
    bucket: Mapped[int] = mapped_column(Integer)


class RequestFeedback(Timestamps, Base):
    """One feedback per request; a later submission replaces it."""

    __tablename__ = "request_feedback"
    __table_args__ = (
        CheckConstraint("score IS NULL OR (score >= 0 AND score <= 1)", name="score_valid"),
        CheckConstraint("score IS NOT NULL OR label IS NOT NULL", name="not_empty"),
        Index("ix_request_feedback_org", "organization_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    score: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    label: Mapped[str | None] = mapped_column(String(64))
    comment: Mapped[str | None] = mapped_column(String(2048))

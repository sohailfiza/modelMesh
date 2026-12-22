"""Evaluation datasets, runs and results (DATABASE_DESIGN §3.7, LLD §12)."""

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
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt, Timestamps, UUIDPrimaryKey

Money = Numeric(20, 10)
RUN_STATUSES = ("queued", "running", "completed", "failed", "cancelled")


class EvaluationDataset(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "evaluation_datasets"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        Index("ix_evaluation_datasets_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    task_type: Mapped[str | None] = mapped_column(String(64))


class EvaluationDatasetVersion(UUIDPrimaryKey, CreatedAt, Base):
    """Immutable: cases are written once, with the version. Edits create a new version."""

    __tablename__ = "evaluation_dataset_versions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "version"),
        CheckConstraint("version >= 1 AND case_count >= 0", name="counts_valid"),
        Index("ix_evaluation_dataset_versions_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_datasets.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer)
    case_count: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class EvaluationCase(UUIDPrimaryKey, Base):
    __tablename__ = "evaluation_cases"
    __table_args__ = (
        UniqueConstraint("dataset_version_id", "ordinal"),
        Index("ix_evaluation_cases_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    dataset_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_dataset_versions.id", ondelete="CASCADE")
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    external_id: Mapped[str | None] = mapped_column(String(200))
    input: Mapped[dict[str, Any]]
    reference: Mapped[Any | None] = mapped_column(JSONB)  # any JSON value; null = no reference
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", server_default=text("'{}'::jsonb")
    )


class EvaluationRun(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "evaluation_runs"
    __table_args__ = (
        CheckConstraint(f"status IN {RUN_STATUSES!r}", name="status_valid"),
        Index(
            "ix_evaluation_runs_org_project_created",
            "organization_id",
            "project_id",
            text("created_at DESC"),
        ),
        Index("ix_evaluation_runs_dataset_version", "dataset_version_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    dataset_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_dataset_versions.id")  # NO ACTION: see DATABASE_DESIGN §3.6
    )
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'queued'"))
    config: Mapped[dict[str, Any]]
    total_pairs: Mapped[int] = mapped_column(Integer)
    summary: Mapped[dict[str, Any] | None]
    limitations: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    error: Mapped[dict[str, Any] | None]
    cost_usd: Mapped[Decimal] = mapped_column(Money, server_default=text("0"))
    cancel_requested: Mapped[bool] = mapped_column(server_default=text("false"))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class EvaluationRunTarget(UUIDPrimaryKey, Base):
    __tablename__ = "evaluation_run_targets"
    __table_args__ = (
        UniqueConstraint("run_id", "label"),
        Index("ix_evaluation_run_targets_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_runs.id", ondelete="CASCADE"))
    label: Mapped[str] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(String(200))  # model ref, bare name or policy alias
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prompt_versions.id")  # NO ACTION: see DATABASE_DESIGN §3.6
    )
    params: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class EvaluationResult(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "evaluation_results"
    __table_args__ = (
        # Makes resume idempotent: a pair is executed at most once per repetition.
        UniqueConstraint("run_id", "target_id", "case_id", "repetition"),
        Index("ix_evaluation_results_org", "organization_id"),
        Index("ix_evaluation_results_case", "case_id"),
        Index("ix_evaluation_results_target", "target_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_runs.id", ondelete="CASCADE"))
    target_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_run_targets.id", ondelete="CASCADE")
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_cases.id", ondelete="CASCADE")
    )
    repetition: Mapped[int] = mapped_column(Integer)
    request_id: Mapped[
        uuid.UUID | None
    ]  # requests row (no FK: requests follow their own retention)
    output: Mapped[dict[str, Any] | None]
    error: Mapped[dict[str, Any] | None]
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Money)
    scores: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    judge: Mapped[dict[str, Any] | None]

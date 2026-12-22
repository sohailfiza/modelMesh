"""Gateway request log: one ``requests`` row per call plus one row per provider attempt."""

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
    SmallInteger,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt

REQUEST_STATUSES = ("success", "error", "cancelled")
REQUEST_SOURCES = ("gateway", "evaluation", "prompt_test")
CACHE_RESULTS = ("miss", "exact", "semantic", "bypass")
ATTEMPT_OUTCOMES = ("success", "error", "skipped_circuit_open", "skipped_budget")


class RequestLog(CreatedAt, Base):
    __tablename__ = "requests"
    __table_args__ = (
        CheckConstraint(f"status IN {REQUEST_STATUSES!r}", name="status_valid"),
        CheckConstraint(f"source IN {REQUEST_SOURCES!r}", name="source_valid"),
        CheckConstraint(
            f"cache_result IS NULL OR cache_result IN {CACHE_RESULTS!r}", name="cache_valid"
        ),
        Index("ix_requests_org_created", "organization_id", text("created_at DESC")),
        Index("ix_requests_project_created", "project_id", text("created_at DESC")),
        Index("ix_requests_org_model_created", "organization_id", "final_model_id", "created_at"),
        Index("ix_requests_org_status_created", "organization_id", "status", "created_at"),
        Index(
            "ix_requests_client_request_id",
            "client_request_id",
            postgresql_where=text("client_request_id IS NOT NULL"),
        ),
        Index("ix_requests_created_brin", "created_at", postgresql_using="brin"),
        Index(
            "ix_requests_prompt_version",
            "prompt_version_id",
            postgresql_where=text("prompt_version_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, sort_order=-100)  # = request id
    client_request_id: Mapped[str | None] = mapped_column(String(128))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL")
    )
    end_user: Mapped[str | None] = mapped_column(String(256))
    source: Mapped[str] = mapped_column(String(16), server_default=text("'gateway'"))
    endpoint: Mapped[str] = mapped_column(String(64))
    requested_model: Mapped[str] = mapped_column(String(256))
    routing_policy_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("routing_policies.id", ondelete="SET NULL")
    )
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prompt_versions.id", ondelete="SET NULL")
    )
    final_provider: Mapped[str | None] = mapped_column(String(63))
    final_model_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("models.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(16))
    http_status: Mapped[int] = mapped_column(SmallInteger)
    error_type: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    stream: Mapped[bool] = mapped_column(server_default=text("false"))
    cache_result: Mapped[str | None] = mapped_column(String(16))
    cache_similarity: Mapped[float | None]
    attempt_count: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    fallback_used: Mapped[bool] = mapped_column(server_default=text("false"))
    latency_ms: Mapped[int] = mapped_column(Integer)
    ttft_ms: Mapped[int | None] = mapped_column(Integer)
    gateway_overhead_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_source: Mapped[str | None] = mapped_column(String(16))
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))
    routing_decision: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", server_default=text("'{}'::jsonb")
    )


class RequestAttempt(Base):
    __tablename__ = "request_attempts"
    __table_args__ = (
        CheckConstraint(f"outcome IN {ATTEMPT_OUTCOMES!r}", name="outcome_valid"),
        Index("ix_request_attempts_request_id", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, sort_order=-100)
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    attempt_no: Mapped[int] = mapped_column(SmallInteger)
    provider: Mapped[str] = mapped_column(String(63))
    model_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("models.id", ondelete="SET NULL"))
    outcome: Mapped[str] = mapped_column(String(32))
    error_kind: Mapped[str | None] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    retry_delay_ms: Mapped[int | None] = mapped_column(Integer)
    possibly_billed: Mapped[bool] = mapped_column(server_default=text("false"))
    started_at: Mapped[datetime]


class RequestPayload(CreatedAt, Base):
    """Opt-in copy of a request's prompt and response (secret patterns redacted, long strings
    truncated). Written only when the project's or organization's ``payload_logging`` is
    enabled; deleted by ``retention.purge`` after ``expires_at`` and with its request row."""

    __tablename__ = "request_payloads"
    __table_args__ = (
        Index("ix_request_payloads_expires_at", "expires_at"),
        Index("ix_request_payloads_org", "organization_id"),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    request_body: Mapped[dict[str, Any]]
    response_body: Mapped[dict[str, Any] | None]
    expires_at: Mapped[datetime]

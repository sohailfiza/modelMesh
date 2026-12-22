"""Global provider and model registry, plus versioned pricing (platform-admin managed)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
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
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt, Timestamps, UUIDPrimaryKey

MODEL_STATUSES = ("active", "deprecated", "disabled")
CAPABILITIES = ("chat", "streaming", "json_mode", "json_schema", "vision", "tools")
_SLUG_CHECK = r"slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'"
_NAME_CHECK = r"name ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'"
Money = Numeric(20, 10)


class Provider(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "providers"
    __table_args__ = (CheckConstraint(_SLUG_CHECK, name="slug_format"),)

    slug: Mapped[str] = mapped_column(String(63), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    # Non-secret settings only. Credentials come from the environment (ADR-0011).
    config: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class LLMModel(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "models"
    __table_args__ = (
        UniqueConstraint("provider_id", "name"),
        CheckConstraint(f"status IN {MODEL_STATUSES!r}", name="status_valid"),
        CheckConstraint(_NAME_CHECK, name="name_format"),
        CheckConstraint("context_window > 0", name="context_window_positive"),
        CheckConstraint("max_output_tokens > 0", name="max_output_positive"),
        CheckConstraint(
            "default_max_output_tokens > 0 AND default_max_output_tokens <= max_output_tokens",
            name="default_max_output_valid",
        ),
    )

    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(128))  # gateway-facing: "<provider>/<name>"
    provider_model_id: Mapped[str] = mapped_column(String(256))  # vendor id sent upstream
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    context_window: Mapped[int] = mapped_column(Integer)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    default_max_output_tokens: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), server_default=text("'active'"))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", server_default=text("'{}'::jsonb")
    )


class ModelPricing(UUIDPrimaryKey, CreatedAt, Base):
    """Immutable price versions. Exactly one open (``effective_to IS NULL``) row per model."""

    __tablename__ = "model_pricing"
    __table_args__ = (
        UniqueConstraint("model_id", "version"),
        Index(
            "uq_model_pricing_active",
            "model_id",
            unique=True,
            postgresql_where=text("effective_to IS NULL"),
        ),
        CheckConstraint(
            "input_per_mtok >= 0 AND output_per_mtok >= 0 AND cached_input_per_mtok >= 0"
            " AND cache_write_per_mtok >= 0",
            name="prices_non_negative",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to > effective_from", name="window_valid"
        ),
    )

    model_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    input_per_mtok: Mapped[Decimal] = mapped_column(Money)
    output_per_mtok: Mapped[Decimal] = mapped_column(Money)
    cached_input_per_mtok: Mapped[Decimal] = mapped_column(Money)
    cache_write_per_mtok: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'USD'"))
    effective_from: Mapped[datetime]
    effective_to: Mapped[datetime | None]
    source_url: Mapped[str | None] = mapped_column(String(500))
    as_of: Mapped[date | None]
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )

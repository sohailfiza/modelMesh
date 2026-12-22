"""Prompt templates, immutable published versions and movable labels (DATABASE_DESIGN §3.6,
LLD §10)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, Timestamps, UUIDPrimaryKey

PROMPT_VERSION_STATUSES = ("draft", "published", "archived")


class Prompt(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "prompts"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        Index("ix_prompts_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    archived_at: Mapped[datetime | None]


class PromptVersion(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("prompt_id", "version"),
        CheckConstraint(f"status IN {PROMPT_VERSION_STATUSES!r}", name="status_valid"),
        CheckConstraint(
            "(status = 'draft') = (published_at IS NULL)", name="published_at_matches_status"
        ),
        Index("ix_prompt_versions_org", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    # [{role, content}] with {{ variable }} placeholders
    template: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    variables: Mapped[dict[str, Any]]  # JSON Schema (type object) of the variables
    default_model: Mapped[str | None] = mapped_column(String(200))
    default_params: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'draft'"))
    published_at: Mapped[datetime | None]
    changelog: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class PromptLabel(Base):
    """A movable pointer (``production``, ``staging``...) to a published version. Rolling back
    means moving the label to an older version."""

    __tablename__ = "prompt_labels"
    __table_args__ = (
        PrimaryKeyConstraint("prompt_id", "label"),
        Index("ix_prompt_labels_org", "organization_id"),
        Index("ix_prompt_labels_version", "prompt_version_id"),
    )

    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    label: Mapped[str] = mapped_column(String(64))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    prompt_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prompt_versions.id")  # NO ACTION: see DATABASE_DESIGN §3.6
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())

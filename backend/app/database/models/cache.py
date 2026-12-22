"""Semantic response cache (DATABASE_DESIGN §3.9, ADR-0009)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import ForeignKey, Index, Integer, LargeBinary, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, CreatedAt, UUIDPrimaryKey

# Fixed by the embedding model (bge-small-en-v1.5). Changing models needs a new column/table.
EMBEDDING_DIMENSIONS = 384


class SemanticCacheEntry(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "semantic_cache_entries"
    __table_args__ = (
        Index("ix_semantic_cache_lookup", "organization_id", "namespace", "context_hash"),
        Index(
            "ix_semantic_cache_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_semantic_cache_expires_at", "expires_at"),
        Index("ix_semantic_cache_project", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    namespace: Mapped[bytes] = mapped_column(LargeBinary(32))
    context_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    embedding_model: Mapped[str] = mapped_column(String(128))
    requested_model: Mapped[str] = mapped_column(String(256))
    model_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"))
    response: Mapped[dict[str, Any]]
    source_request_id: Mapped[uuid.UUID | None]
    hit_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    expires_at: Mapped[datetime]

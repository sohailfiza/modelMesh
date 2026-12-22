"""API schemas for cache settings and purges."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.caching.policy import MAX_TTL_S


class CacheSettings(BaseModel):
    """``settings.cache`` on an organization or project. Unset keys inherit from the level
    above (platform defaults <- organization <- project <- request)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "exact", "semantic"] | None = None
    ttl_s: int | None = Field(default=None, ge=1, le=MAX_TTL_S)
    semantic_threshold: float | None = Field(default=None, ge=0.5, le=1.0)
    semantic_max_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    exact_allow_sampling: bool | None = None


def validate_cache_settings(raw: object) -> dict[str, object]:
    return CacheSettings.model_validate(raw).model_dump(exclude_none=True)


class CachePurgeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["organization", "project", "model"]
    id: uuid.UUID | None = Field(
        default=None, description="Project id or model id; omitted for scope=organization."
    )

    @model_validator(mode="after")
    def _id_matches_scope(self) -> CachePurgeIn:
        if (self.scope == "organization") != (self.id is None):
            raise ValueError("id is required for scope project/model and not allowed otherwise")
        return self


class CachePurgeOut(BaseModel):
    scope: str
    id: uuid.UUID | None
    semantic_rows_deleted: int

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PositiveLimit = Annotated[int, Field(gt=0, le=2_000_000_000)] | None
TenantScope = Literal["organization", "project", "api_key", "end_user"]


class LimitValuesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rpm: PositiveLimit = None
    tpm: PositiveLimit = None
    max_concurrent: PositiveLimit = None
    daily_tokens: PositiveLimit = None
    monthly_tokens: PositiveLimit = None


class LimitIn(LimitValuesIn):
    scope_type: TenantScope
    # organization: omit (the org itself); project / api_key: required; end_user: omit
    scope_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _shape(self) -> LimitIn:
        if self.scope_type in ("project", "api_key") and self.scope_id is None:
            raise ValueError(f"scope_id is required for scope_type '{self.scope_type}'")
        if self.scope_type == "end_user" and self.scope_id is not None:
            raise ValueError("end_user limits are per-end-user defaults and take no scope_id")
        return self


class LimitsPut(BaseModel):
    """Declarative: the organization's limit rows become exactly this list."""

    model_config = ConfigDict(extra="forbid")
    limits: list[LimitIn] = Field(default_factory=list, max_length=500)


class LimitOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID | None
    scope_type: str
    scope_id: uuid.UUID | None
    rpm: int | None
    tpm: int | None
    max_concurrent: int | None
    daily_tokens: int | None
    monthly_tokens: int | None
    updated_at: datetime

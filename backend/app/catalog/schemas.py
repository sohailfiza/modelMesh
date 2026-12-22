from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.database.models.catalog import CAPABILITIES

CapabilityName = Literal[CAPABILITIES]  # type: ignore[valid-type]
ModelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
Price = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=10)]


class ProviderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    display_name: str
    enabled: bool
    configured: bool = False  # credentials present in this deployment (never the credential)


class ProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    enabled: bool | None = None


class PricingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_per_mtok: Price
    output_per_mtok: Price
    cached_input_per_mtok: Price | None = None  # default: input price
    cache_write_per_mtok: Price | None = None  # default: input price
    effective_from: datetime | None = None  # default: now
    source_url: Annotated[str, Field(max_length=500, pattern=r"^https://")] | None = None
    as_of: date | None = None
    notes: Annotated[str, Field(max_length=2000)] | None = None


class PricingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    model_id: uuid.UUID
    version: int
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal
    cache_write_per_mtok: Decimal
    currency: str
    effective_from: datetime
    effective_to: datetime | None
    source_url: str | None
    as_of: date | None
    notes: str | None
    created_at: datetime


class ModelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Annotated[str, Field(min_length=1, max_length=63)]
    name: ModelName
    provider_model_id: Annotated[str, Field(min_length=1, max_length=256)]
    capabilities: list[CapabilityName] = Field(default_factory=lambda: ["chat", "streaming"])
    context_window: Annotated[int, Field(gt=0)]
    max_output_tokens: Annotated[int, Field(gt=0)]
    default_max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    pricing: PricingIn | None = None

    @model_validator(mode="after")
    def _limits(self) -> ModelCreate:
        if (
            self.default_max_output_tokens is not None
            and self.default_max_output_tokens > self.max_output_tokens
        ):
            raise ValueError("default_max_output_tokens cannot exceed max_output_tokens")
        if self.max_output_tokens > self.context_window:
            raise ValueError("max_output_tokens cannot exceed context_window")
        return self


class ModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_model_id: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    capabilities: list[CapabilityName] | None = None
    context_window: Annotated[int, Field(gt=0)] | None = None
    max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    default_max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    status: Literal["active", "deprecated", "disabled"] | None = None
    metadata: dict[str, Any] | None = None


class ModelOut(BaseModel):
    id: uuid.UUID
    provider: str
    name: str
    ref: str
    provider_model_id: str
    capabilities: list[str]
    context_window: int
    max_output_tokens: int
    default_max_output_tokens: int
    status: str
    metadata: dict[str, Any]
    pricing: PricingOut | None
    created_at: datetime
    updated_at: datetime

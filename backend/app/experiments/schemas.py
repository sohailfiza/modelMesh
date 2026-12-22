"""Admin API payloads for experiments (API_DESIGN §5, Experiments)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.experiments.assign import BUCKETS

VariantName = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
Metric = Literal["error_rate", "latency_ms", "cost_usd", "feedback_score"]
Unit = Literal["request", "end_user", "api_key"]


class MatchIn(BaseModel):
    """Which gateway requests are eligible. Both given: requests for that model that also use
    that prompt."""

    model_config = ConfigDict(extra="forbid")
    model: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, description="The requested `model` value: a model ref, name or alias."
    )
    prompt: Annotated[str, Field(min_length=1, max_length=128)] | None = Field(
        default=None, description="The name of a managed prompt used via modelmesh.prompt."
    )

    @model_validator(mode="after")
    def _not_empty(self) -> MatchIn:
        if self.model is None and self.prompt is None:
            raise ValueError("match needs a model, a prompt or both")
        return self

    @property
    def key(self) -> str:
        return f"model={self.model or '*'}|prompt={self.prompt or '*'}"


class VariantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: VariantName
    weight: Annotated[int, Field(ge=0, le=BUCKETS)] = Field(
        description="Share of traffic in basis points; all variants sum to 10000."
    )
    model: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, description="Route this variant's requests to this model instead."
    )
    prompt_version: Annotated[int, Field(ge=1)] | None = Field(
        default=None,
        description="Render this version of the matched prompt instead (needs match.prompt).",
    )


def _check_variants(variants: list[VariantIn], match: MatchIn | None) -> None:
    if sum(v.weight for v in variants) != BUCKETS:
        raise ValueError(f"variant weights must sum to {BUCKETS}")
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise ValueError("variant names must be unique")
    if match is not None and match.prompt is None and any(v.prompt_version for v in variants):
        raise ValueError("a variant with prompt_version needs match.prompt")


class ExperimentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=200)]
    hypothesis: Annotated[str, Field(max_length=4000)] | None = None
    assignment_unit: Unit = "end_user"
    match: MatchIn
    variants: Annotated[list[VariantIn], Field(min_length=2, max_length=10)] = Field(
        description="The first variant is the control."
    )
    primary_metric: Metric = "error_rate"
    min_samples_per_variant: Annotated[int, Field(ge=1, le=10_000_000)] = 200
    alpha: Annotated[float, Field(gt=0, lt=0.5)] = 0.05
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    @model_validator(mode="after")
    def _check(self) -> ExperimentCreate:
        _check_variants(self.variants, self.match)
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class ExperimentPatch(BaseModel):
    """Metadata can change while draft or paused; variants only while draft."""

    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    hypothesis: Annotated[str, Field(max_length=4000)] | None = None
    variants: Annotated[list[VariantIn], Field(min_length=2, max_length=10)] | None = None
    primary_metric: Metric | None = None
    min_samples_per_variant: Annotated[int, Field(ge=1, le=10_000_000)] | None = None
    alpha: Annotated[float, Field(gt=0, lt=0.5)] | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    @model_validator(mode="after")
    def _check(self) -> ExperimentPatch:
        if self.variants is not None:
            _check_variants(self.variants, None)
        return self


class VariantOut(BaseModel):
    id: uuid.UUID
    name: str
    ordinal: int
    weight: int
    model: str | None
    prompt_version_id: uuid.UUID | None
    prompt_version: int | None = None


class ExperimentOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    hypothesis: str | None
    status: str
    assignment_unit: str
    match: dict[str, str | None]
    primary_metric: str
    min_samples_per_variant: int
    alpha: float
    starts_at: datetime | None
    ends_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    variants: list[VariantOut]
    created_at: datetime
    updated_at: datetime


class ExperimentResults(BaseModel):
    experiment_id: uuid.UUID
    status: str
    final: bool
    result: dict[str, Any]

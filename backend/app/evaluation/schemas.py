"""API and internal schemas for datasets, runs and results."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.providers.schemas import ChatMessage, ResponseFormat

MAX_CASES_PER_VERSION = 10_000
MAX_TARGETS = 10
MAX_METRICS = 12

Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- datasets -----------------------------------------------------------------------------


class CaseInput(BaseModel):
    """Either a full message list or a single user ``prompt`` (shorthand)."""

    model_config = ConfigDict(extra="forbid")
    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=256)] | None = None
    prompt: Annotated[str, Field(min_length=1, max_length=100_000)] | None = None

    @model_validator(mode="after")
    def _one_of(self) -> CaseInput:
        if (self.messages is None) == (self.prompt is None):
            raise ValueError("give exactly one of 'messages' or 'prompt'")
        return self

    def to_messages(self) -> list[ChatMessage]:
        if self.messages is not None:
            return self.messages
        assert self.prompt is not None
        return [ChatMessage(role="user", content=self.prompt)]


class CaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: CaseInput
    reference: Any | None = Field(
        default=None,
        description="Expected answer: a string for text metrics, a number for numeric_tolerance, "
        "any JSON value otherwise. Null when the case has no reference.",
    )
    external_id: Annotated[str, Field(max_length=200)] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class DatasetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=200)]
    description: Annotated[str, Field(max_length=4000)] | None = None
    task_type: Annotated[str, Field(max_length=64)] | None = None


class VersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: Annotated[list[CaseIn], Field(min_length=1, max_length=MAX_CASES_PER_VERSION)]
    notes: Annotated[str, Field(max_length=4000)] | None = None


class VersionOut(ORM):
    id: uuid.UUID
    dataset_id: uuid.UUID
    version: int
    case_count: int
    content_hash: str
    notes: str | None
    created_by: uuid.UUID | None
    created_at: datetime

    @field_validator("content_hash", mode="before")
    @classmethod
    def _hex(cls, v: object) -> object:
        return v.hex() if isinstance(v, bytes) else v


class DatasetOut(ORM):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    description: str | None
    task_type: str | None
    created_at: datetime
    updated_at: datetime
    latest_version: int | None = None


class DatasetDetail(DatasetOut):
    versions: list[VersionOut] = Field(default_factory=list)


class CaseOut(ORM):
    id: uuid.UUID
    ordinal: int
    external_id: str | None
    input: dict[str, Any]
    reference: Any | None
    metadata: dict[str, Any] = Field(validation_alias="metadata_")


# --- runs ---------------------------------------------------------------------------------


class TargetParams(BaseModel):
    """Generation parameters applied to every case for one target."""

    model_config = ConfigDict(extra="forbid")
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    max_tokens: Annotated[int, Field(ge=1, le=100_000)] | None = None
    stop: list[Annotated[str, Field(max_length=64)]] | None = Field(default=None, max_length=16)
    seed: int | None = None
    response_format: ResponseFormat | None = None


class TargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Label
    model: Annotated[str, Field(min_length=1, max_length=200)] = Field(
        description="A model ref (provider/model), a unique bare model name, or a routing "
        "policy alias of the project."
    )
    params: TargetParams = Field(default_factory=TargetParams)


class MetricIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=64)]
    config: dict[str, Any] = Field(default_factory=dict)


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=200)]
    dataset_id: uuid.UUID
    dataset_version: Annotated[int, Field(ge=1)] | None = Field(
        default=None, description="Defaults to the dataset's latest version."
    )
    targets: Annotated[list[TargetIn], Field(min_length=1, max_length=MAX_TARGETS)]
    metrics: Annotated[list[MetricIn], Field(min_length=1, max_length=MAX_METRICS)]
    repetitions: Annotated[int, Field(ge=1, le=10)] = 1
    concurrency: Annotated[int, Field(ge=1, le=32)] = 4
    max_cost_usd: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=6)] | None = None

    @model_validator(mode="after")
    def _unique(self) -> RunCreate:
        labels = [t.label for t in self.targets]
        if len(set(labels)) != len(labels):
            raise ValueError("target labels must be unique")
        names = [m.name for m in self.metrics]
        if len(set(names)) != len(names):
            raise ValueError("each metric may appear once")
        return self


class TargetOut(ORM):
    id: uuid.UUID
    label: str
    model: str
    params: dict[str, Any]


class RunOut(ORM):
    id: uuid.UUID
    project_id: uuid.UUID
    dataset_version_id: uuid.UUID
    name: str
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    config: dict[str, Any]
    total_pairs: int
    completed_pairs: int = 0
    cost_usd: Decimal
    limitations: dict[str, Any]
    error: dict[str, Any] | None
    cancel_requested: bool
    started_at: datetime | None
    finished_at: datetime | None
    created_by: uuid.UUID | None
    created_at: datetime
    targets: list[TargetOut] = Field(default_factory=list)


class ResultOut(ORM):
    id: uuid.UUID
    target_id: uuid.UUID
    case_id: uuid.UUID
    repetition: int
    request_id: uuid.UUID | None
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    scores: dict[str, Any]
    judge: dict[str, Any] | None
    created_at: datetime

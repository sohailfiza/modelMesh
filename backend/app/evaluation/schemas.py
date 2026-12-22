"""API and internal schemas for datasets, runs and results."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.gateway.schemas import GenerationParams, PromptLabel
from app.providers.schemas import ChatMessage

MAX_CASES_PER_VERSION = 10_000
MAX_TARGETS = 10
MAX_METRICS = 12

Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- datasets -----------------------------------------------------------------------------


class CaseInput(BaseModel):
    """A full message list, a single user ``prompt`` (shorthand), or ``variables`` for targets
    that render a managed prompt (optionally with ``messages`` appended after it)."""

    model_config = ConfigDict(extra="forbid")
    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=256)] | None = None
    prompt: Annotated[str, Field(min_length=1, max_length=100_000)] | None = None
    variables: dict[Annotated[str, Field(max_length=64)], Any] | None = None

    @model_validator(mode="after")
    def _one_of(self) -> CaseInput:
        if self.messages is not None and self.prompt is not None:
            raise ValueError("give either 'messages' or 'prompt', not both")
        if self.prompt is not None and self.variables is not None:
            raise ValueError("'prompt' cannot be combined with 'variables'")
        if self.messages is None and self.prompt is None and self.variables is None:
            raise ValueError("give 'messages', 'prompt' or 'variables'")
        return self

    def to_messages(self) -> list[ChatMessage]:
        """The case's own messages; empty for a variables-only case."""
        if self.messages is not None:
            return self.messages
        if self.prompt is not None:
            return [ChatMessage(role="user", content=self.prompt)]
        return []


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


# Generation parameters applied to every case for one target.
TargetParams = GenerationParams


class TargetPrompt(BaseModel):
    """Render a managed prompt for every case, with the case's ``input.variables``. A label is
    resolved to a version when the run is created, so a later label move does not change it."""

    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=128)]
    version: Annotated[int, Field(ge=1)] | None = None
    label: PromptLabel | None = None

    @model_validator(mode="after")
    def _one_selector(self) -> TargetPrompt:
        if self.version is not None and self.label is not None:
            raise ValueError("give either version or label, not both")
        return self


class TargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Label
    model: Annotated[str, Field(min_length=1, max_length=200)] | None = Field(
        default=None,
        description="A model ref (provider/model), a unique bare model name, or a routing "
        "policy alias of the project. Optional when the target's prompt version has a default "
        "model.",
    )
    params: TargetParams = Field(default_factory=TargetParams)
    prompt: TargetPrompt | None = None

    @model_validator(mode="after")
    def _model_or_prompt(self) -> TargetIn:
        if self.model is None and self.prompt is None:
            raise ValueError("a target needs a model or a prompt")
        return self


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
    prompt_version_id: uuid.UUID | None = None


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

"""Admin API payloads for prompt management (API_DESIGN §5, Prompts)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.gateway.schemas import GenerationParams, PromptLabel
from app.providers.schemas import ChatMessage

PromptName = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
]
Tag = Annotated[str, Field(min_length=1, max_length=64)]
EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


class TemplateMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "developer", "user", "assistant"]
    content: Annotated[str, Field(max_length=100_000)]


class PromptCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: PromptName
    description: Annotated[str, Field(max_length=2000)] | None = None
    tags: list[Tag] = Field(default_factory=list, max_length=20)


class PromptPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(max_length=2000)] | None = None
    tags: list[Tag] | None = Field(default=None, max_length=20)
    archived: bool | None = None


class PromptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    description: str | None
    tags: list[str]
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    latest_version: int | None = None
    labels: dict[str, int] = Field(default_factory=dict)


class VersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template: Annotated[list[TemplateMessage], Field(min_length=1, max_length=64)]
    variables: dict[str, Any] = Field(
        default_factory=lambda: dict(EMPTY_SCHEMA),
        description="JSON Schema (type: object) of the variables; properties are the names "
        "the template may use.",
    )
    default_model: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    default_params: GenerationParams = Field(default_factory=GenerationParams)
    changelog: Annotated[str, Field(max_length=2000)] | None = None


class VersionPatch(BaseModel):
    """Edits a draft. Published versions are immutable."""

    model_config = ConfigDict(extra="forbid")
    template: Annotated[list[TemplateMessage], Field(min_length=1, max_length=64)] | None = None
    variables: dict[str, Any] | None = None
    default_model: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    default_params: GenerationParams | None = None
    changelog: Annotated[str, Field(max_length=2000)] | None = None


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    prompt_id: uuid.UUID
    version: int
    status: str
    template: list[dict[str, Any]]
    variables: dict[str, Any]
    default_model: str | None
    default_params: dict[str, Any]
    changelog: str | None
    published_at: datetime | None
    created_by: uuid.UUID | None
    created_at: datetime


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: PromptLabel | None = Field(
        default=None, description="Also point this label at the newly published version."
    )


class LabelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[int, Field(ge=1)]


class LabelOut(BaseModel):
    label: str
    version: int
    prompt_version_id: uuid.UUID
    updated_at: datetime


class PromptTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    variables: dict[str, Any] = Field(default_factory=dict)
    messages: Annotated[list[ChatMessage], Field(max_length=256)] = Field(default_factory=list)
    model: Annotated[str, Field(min_length=1, max_length=200)] | None = Field(
        default=None, description="Defaults to the version's default_model."
    )
    params: GenerationParams = Field(default_factory=GenerationParams)


class PromptTestOut(BaseModel):
    request_id: uuid.UUID
    prompt_version_id: uuid.UUID
    model: str
    provider: str
    content: str
    finish_reason: str | None
    usage: dict[str, Any]
    cost_usd: Decimal | None
    latency_ms: int

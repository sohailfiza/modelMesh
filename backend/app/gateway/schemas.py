"""OpenAI-compatible request body for ``POST /v1/chat/completions`` plus the ``modelmesh``
extension object (API_DESIGN §3).

Unknown top-level parameters are rejected rather than silently ignored: a client sending, for
example, ``tools`` must not believe tools were applied.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.database.models.policies import STRATEGIES
from app.providers.schemas import ChatMessage, ChatRequest, ResponseFormat

MAX_METADATA_BYTES = 4096
MAX_VARIABLES_BYTES = 256 * 1024
MetadataValue = str | int | float | bool | None


class RoutingOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: Literal[STRATEGIES] | None = None  # type: ignore[valid-type]
    max_cost_usd: Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=10)] | None = None
    max_latency_ms: Annotated[int, Field(gt=0, le=600_000)] | None = None
    fallback: bool | None = None


class CacheOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "exact", "semantic"] | None = None
    ttl_s: Annotated[int, Field(ge=1, le=7 * 86_400)] | None = None
    # True: never answer from the semantic cache (approximate matches), exact cache still allowed.
    exact_output_required: bool = False


class GenerationParams(BaseModel):
    """Generation parameters stored with a prompt version or an evaluation target. Each one
    applies only where the request itself leaves the parameter unset."""

    model_config = ConfigDict(extra="forbid")
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    max_tokens: Annotated[int, Field(ge=1, le=100_000)] | None = None
    stop: list[Annotated[str, Field(max_length=64)]] | None = Field(default=None, max_length=16)
    seed: int | None = None
    response_format: ResponseFormat | None = None


PromptLabel = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_.-]*$")]


class PromptRef(BaseModel):
    """Render a managed prompt (LLD §10). The rendered messages come first; the request's own
    ``messages`` are appended after them."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=128)]
    # A published version by number, or the version a label points at (default "production").
    version: Annotated[int, Field(ge=1)] | None = None
    label: PromptLabel | None = None
    variables: dict[Annotated[str, Field(max_length=64)], Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_selector(self) -> PromptRef:
        if self.version is not None and self.label is not None:
            raise ValueError("give either version or label, not both")
        if len(json.dumps(self.variables, default=str)) > MAX_VARIABLES_BYTES:
            raise ValueError(f"variables must be at most {MAX_VARIABLES_BYTES} bytes as JSON")
        return self


class ModelMeshOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routing: RoutingOptions | None = None
    cache: CacheOptions | None = None
    prompt: PromptRef | None = None
    metadata: dict[Annotated[str, Field(max_length=64)], MetadataValue] | None = None
    debug: bool = False

    @field_validator("metadata")
    @classmethod
    def _metadata_size(cls, v: dict[str, MetadataValue] | None) -> dict[str, MetadataValue] | None:
        if v is not None and len(json.dumps(v)) > MAX_METADATA_BYTES:
            raise ValueError(f"metadata must be at most {MAX_METADATA_BYTES} bytes as JSON")
        return v


class StreamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_usage: bool = False


class GatewayChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Optional only when modelmesh.prompt is given and its version has a default model.
    model: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    # May be empty when modelmesh.prompt supplies the messages.
    messages: Annotated[list[ChatMessage], Field(max_length=2048)] = Field(default_factory=list)
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    max_tokens: Annotated[int, Field(ge=1)] | None = None
    max_completion_tokens: Annotated[int, Field(ge=1)] | None = None
    stop: str | Annotated[list[str], Field(max_length=16)] | None = None
    seed: int | None = None
    response_format: ResponseFormat | None = None
    user: Annotated[str, Field(max_length=256)] | None = None
    n: Literal[1] | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None
    modelmesh: ModelMeshOptions | None = None

    @model_validator(mode="after")
    def _check(self) -> GatewayChatRequest:
        both = self.max_tokens is not None and self.max_completion_tokens is not None
        if both and self.max_tokens != self.max_completion_tokens:
            raise ValueError("max_tokens and max_completion_tokens disagree; send one")
        if self.stream_options is not None and not self.stream:
            raise ValueError("stream_options is only valid when stream is true")
        if self.options.prompt is None:
            if self.model is None:
                raise ValueError("model is required")
            if not self.messages:
                raise ValueError("messages must contain at least one message")
        return self

    @property
    def model_name(self) -> str:
        """The model to route. Set on every request that reaches routing: either sent by the
        client or filled in from the prompt version's default by the gateway."""
        assert self.model is not None, "model is resolved before routing"
        return self.model

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def options(self) -> ModelMeshOptions:
        return self.modelmesh or ModelMeshOptions()

    def to_canonical(self) -> ChatRequest:
        """The provider-agnostic request. ``model`` and ``max_tokens`` are set per candidate."""
        stop = [self.stop] if isinstance(self.stop, str) else self.stop
        return ChatRequest(
            model=self.model_name,
            messages=self.messages,
            temperature=self.temperature,
            top_p=self.top_p,
            max_tokens=self.output_limit,
            stop=stop,
            seed=self.seed,
            response_format=self.response_format,
            user=self.user,
        )

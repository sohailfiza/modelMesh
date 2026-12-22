"""OpenAI-compatible request body for ``POST /v1/chat/completions`` plus the ``modelmesh``
extension object (API_DESIGN §3).

Unknown top-level parameters are rejected rather than silently ignored: a client sending, for
example, ``tools`` must not believe tools were applied.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.database.models.policies import STRATEGIES
from app.providers.schemas import ChatMessage, ChatRequest, ResponseFormat

MAX_METADATA_BYTES = 4096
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


class ModelMeshOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routing: RoutingOptions | None = None
    cache: CacheOptions | None = None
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

    model: Annotated[str, Field(min_length=1, max_length=256)]
    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=2048)]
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
        return self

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
            model=self.model,
            messages=self.messages,
            temperature=self.temperature,
            top_p=self.top_p,
            max_tokens=self.output_limit,
            stop=stop,
            seed=self.seed,
            response_format=self.response_format,
            user=self.user,
        )

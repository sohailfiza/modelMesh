"""Canonical, provider-agnostic request and response types (LLD §3.1).

``ChatRequest`` is validated input (Pydantic). Responses and stream events are internal value
objects produced by adapters on the hot path, so they are plain slotted dataclasses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# --- Request ------------------------------------------------------------------------------------


class TextPart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    text: str


class ImageURL(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=20_000_000)  # data: URIs can be large; body limit applies first
    detail: Literal["auto", "low", "high"] | None = None


class ImagePart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["image_url"]
    image_url: ImageURL


ContentPart = Annotated[TextPart | ImagePart, Field(discriminator="type")]


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[ContentPart]
    name: str | None = Field(default=None, max_length=64)

    def text(self) -> str:
        """Concatenated text content (images ignored)."""
        if isinstance(self.content, str):
            return self.content
        return "".join(p.text for p in self.content if isinstance(p, TextPart))

    def has_images(self) -> bool:
        return not isinstance(self.content, str) and any(
            isinstance(p, ImagePart) for p in self.content
        )


class JsonSchemaSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: str = Field(max_length=64)
    description: str | None = None
    json_schema: dict[str, Any] = Field(alias="schema")
    strict: bool | None = None


class ResponseFormat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchemaSpec | None = None


class ChatRequest(BaseModel):
    """A chat request addressed to one provider-native model (i.e. after routing)."""

    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=200)
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1)
    stop: list[str] | None = Field(default=None, max_length=16)
    seed: int | None = None
    response_format: ResponseFormat | None = None
    user: str | None = Field(default=None, max_length=256)

    def wants_json(self) -> bool:
        return self.response_format is not None and self.response_format.type != "text"


# --- Capabilities & model info ------------------------------------------------------------------


class Capability(StrEnum):
    CHAT = "chat"
    STREAMING = "streaming"
    JSON_MODE = "json_mode"
    JSON_SCHEMA = "json_schema"
    VISION = "vision"
    TOOLS = "tools"


@dataclass(frozen=True, slots=True)
class ProviderModelInfo:
    id: str
    provider: str
    display_name: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None


# --- Response -----------------------------------------------------------------------------------


class FinishReason(StrEnum):
    STOP = "stop"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    TOOL_CALLS = "tool_calls"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class Usage:
    """Token usage, normalized across providers.

    ``input_tokens`` is the *total* prompt size, including tokens read from a provider-side cache
    (``cached_input_tokens``) and tokens written to it (``cache_write_tokens``).
    ``output_tokens`` is the total billed output, including reasoning/thinking tokens
    (``reasoning_tokens`` is informational and already included).
    """

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    source: Literal["provider", "estimated"] = "provider"

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class ChatResponse:
    id: str
    provider: str
    model: str  # as reported by the provider
    content: str
    finish_reason: FinishReason
    usage: Usage | None  # None when the provider reported nothing; callers estimate


@dataclass(frozen=True, slots=True)
class StreamDelta:
    content: str
    type: Literal["delta"] = "delta"


@dataclass(frozen=True, slots=True)
class StreamUsage:
    usage: Usage
    type: Literal["usage"] = "usage"


@dataclass(frozen=True, slots=True)
class StreamFinish:
    finish_reason: FinishReason
    response_id: str | None = None
    model: str | None = None
    type: Literal["finish"] = "finish"


StreamEvent = StreamDelta | StreamUsage | StreamFinish


@dataclass(slots=True)
class StreamAccumulator:
    """Collects stream events into totals (used by tests and, later, by the gateway)."""

    content: list[str] = field(default_factory=list)
    usage: Usage | None = None
    finish_reason: FinishReason | None = None
    response_id: str | None = None

    def add(self, event: StreamEvent) -> None:
        if isinstance(event, StreamDelta):
            self.content.append(event.content)
        elif isinstance(event, StreamUsage):
            self.usage = event.usage
        else:
            self.finish_reason = event.finish_reason
            self.response_id = event.response_id or self.response_id

    @property
    def text(self) -> str:
        return "".join(self.content)

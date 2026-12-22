"""Deterministic in-process mock provider with fault injection.

Used by CI, local development and load tests, so no paid keys are needed. The model id selects a
base behavior plus ``+``-separated modifiers, for example ``echo+latency-200ms+fail-rate-0.3``.

Base models:
  ``echo``   replies ``"Echo: <last user message>"``
  ``lorem``  replies with lorem-ipsum words (length capped by ``max_tokens``, default 32 words)
  ``json``   replies ``{"echo": "<last user message>"}``
  ``judge``  replies like an LLM judge (``{"score": n, "rationale": ...}``) for prompts built by
             ``app.evaluation.judge``: 5 when the ``<answer>`` contains the ``<reference>``
             (case-insensitive), 1 when it does not, 3 when there is no reference. Deterministic,
             for tests and demos; it does not judge quality.

Modifiers:
  ``latency-<N>ms``    delay before the response / first token
  ``tpt-<N>ms``        delay between streamed tokens
  ``fail-rate-<p>``    raise a server error with probability p (0..1)
  ``error-<code>``     always fail: 400, 401, 404, 429, 500, 503, quota, context, content-filter
  ``timeout``          sleep for the read timeout, then raise a timeout
  ``invalid-response`` fail as if the provider returned an unparseable body
  ``abort-after-<N>``  streams: drop the connection after N tokens
  ``no-usage``         report no usage (forces estimation upstream)
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from app.core.ids import uuid7
from app.providers.base import BaseLLMProvider, ProviderConfig
from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.http import ProviderTimeout
from app.providers.schemas import (
    ChatRequest,
    ChatResponse,
    FinishReason,
    ProviderModelInfo,
    StreamDelta,
    StreamEvent,
    StreamFinish,
    StreamUsage,
    Usage,
)

BASE_MODELS = ("echo", "lorem", "json", "judge")
_LOREM = [
    "lorem",
    "ipsum",
    "dolor",
    "sit",
    "amet",
    "consectetur",
    "adipiscing",
    "elit",
    "sed",
    "do",
    "eiusmod",
    "tempor",
    "incididunt",
    "ut",
    "labore",
    "et",
    "dolore",
    "magna",
    "aliqua",
    "ut",
    "enim",
    "ad",
    "minim",
    "veniam",
    "quis",
    "nostrud",
    "exercitation",
    "ullamco",
]
_ERRORS: dict[str, tuple[ProviderErrorKind, int | None]] = {
    "400": (ProviderErrorKind.INVALID_REQUEST, 400),
    "401": (ProviderErrorKind.AUTHENTICATION, 401),
    "404": (ProviderErrorKind.NOT_FOUND, 404),
    "429": (ProviderErrorKind.RATE_LIMITED, 429),
    "500": (ProviderErrorKind.SERVER_ERROR, 500),
    "503": (ProviderErrorKind.OVERLOADED, 503),
    "quota": (ProviderErrorKind.QUOTA_EXCEEDED, 429),
    "context": (ProviderErrorKind.CONTEXT_LENGTH, 400),
    "content-filter": (ProviderErrorKind.CONTENT_FILTER, 400),
}
_TOKEN_RE = re.compile(r"\S+\s*")
DEFAULT_LOREM_WORDS = 32


@dataclass(frozen=True, slots=True)
class MockBehavior:
    base: str
    latency_s: float = 0.0
    per_token_s: float = 0.0
    fail_rate: float = 0.0
    error: str | None = None
    timeout: bool = False
    invalid_response: bool = False
    abort_after: int | None = None
    no_usage: bool = False

    @classmethod
    def parse(cls, model: str) -> MockBehavior:
        base, *mods = model.removeprefix("mock/").split("+")
        if base not in BASE_MODELS:
            raise ProviderError(
                ProviderErrorKind.NOT_FOUND, provider="mock", message=f"unknown mock model {base!r}"
            )
        kw: dict[str, object] = {}
        for mod in mods:
            if m := re.fullmatch(r"latency-(\d+)ms", mod):
                kw["latency_s"] = int(m.group(1)) / 1000
            elif m := re.fullmatch(r"tpt-(\d+)ms", mod):
                kw["per_token_s"] = int(m.group(1)) / 1000
            elif m := re.fullmatch(r"fail-rate-(0(?:\.\d+)?|1(?:\.0+)?)", mod):
                kw["fail_rate"] = float(m.group(1))
            elif m := re.fullmatch(r"error-(.+)", mod):
                if m.group(1) not in _ERRORS:
                    raise ProviderError(
                        ProviderErrorKind.INVALID_REQUEST,
                        provider="mock",
                        message=f"bad modifier {mod}",
                    )
                kw["error"] = m.group(1)
            elif m := re.fullmatch(r"abort-after-(\d+)", mod):
                kw["abort_after"] = int(m.group(1))
            elif mod == "timeout":
                kw["timeout"] = True
            elif mod == "invalid-response":
                kw["invalid_response"] = True
            elif mod == "no-usage":
                kw["no_usage"] = True
            else:
                raise ProviderError(
                    ProviderErrorKind.INVALID_REQUEST,
                    provider="mock",
                    message=f"bad modifier {mod!r}",
                )
        return cls(base=base, **kw)  # type: ignore[arg-type]


def count_tokens(text: str) -> int:
    """Rough token count (~4 chars per token) used for mock input accounting."""
    return max(1, math.ceil(len(text) / 4)) if text else 0


class MockProvider(BaseLLMProvider):
    adapter = "mock"

    def __init__(
        self,
        config: ProviderConfig | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        super().__init__(config or ProviderConfig(name="mock"), client)
        self.rng = rng or random.Random()  # noqa: S311 - fault injection, not security

    async def list_models(self) -> list[ProviderModelInfo]:
        return [
            ProviderModelInfo(
                id=m, provider=self.name, context_window=128_000, max_output_tokens=4096
            )
            for m in BASE_MODELS
        ]

    def normalize_error(self, response: httpx.Response) -> ProviderError:  # pragma: no cover
        return self.error(ProviderErrorKind.SERVER_ERROR, f"HTTP {response.status_code}")

    # --- Behavior -------------------------------------------------------------------------

    def _output(self, behavior: MockBehavior, req: ChatRequest) -> tuple[list[str], FinishReason]:
        last_user = next((m.text() for m in reversed(req.messages) if m.role == "user"), "")
        if behavior.base == "echo":
            text = f"Echo: {last_user}"
        elif behavior.base == "json":
            text = json.dumps({"echo": last_user})
        elif behavior.base == "judge":
            text = _mock_verdict(last_user)
        else:
            n = req.max_tokens or DEFAULT_LOREM_WORDS
            text = " ".join(_LOREM[i % len(_LOREM)] for i in range(n))
        tokens = _TOKEN_RE.findall(text) or [text]
        if req.max_tokens is not None and len(tokens) > req.max_tokens:
            return tokens[: req.max_tokens], FinishReason.LENGTH
        return tokens, FinishReason.STOP

    def _usage(self, behavior: MockBehavior, req: ChatRequest, output_tokens: int) -> Usage | None:
        if behavior.no_usage:
            return None
        prompt = sum(count_tokens(m.text()) + 3 for m in req.messages)
        return Usage(input_tokens=prompt, output_tokens=output_tokens)

    async def _preflight(self, behavior: MockBehavior, timeout: ProviderTimeout | None) -> None:
        if behavior.timeout:
            await asyncio.sleep((timeout or ProviderTimeout()).read)
            raise self.error(ProviderErrorKind.TIMEOUT, "read timeout", possibly_billed=True)
        if behavior.latency_s:
            await asyncio.sleep(behavior.latency_s)
        if behavior.error is not None:
            kind, status = _ERRORS[behavior.error]
            retry_after = 1.0 if kind is ProviderErrorKind.RATE_LIMITED else None
            raise self.error(
                kind, f"injected {behavior.error}", status_code=status, retry_after_s=retry_after
            )
        if behavior.fail_rate and self.rng.random() < behavior.fail_rate:
            raise self.error(
                ProviderErrorKind.SERVER_ERROR, "injected random failure", status_code=500
            )
        if behavior.invalid_response:
            raise self.invalid_response("injected invalid response")

    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse:
        behavior = MockBehavior.parse(req.model)
        await self._preflight(behavior, timeout)
        tokens, finish = self._output(behavior, req)
        return ChatResponse(
            id=f"mock-{uuid7()}",
            provider=self.name,
            model=req.model,
            content="".join(tokens).rstrip(),
            finish_reason=finish,
            usage=self._usage(behavior, req, len(tokens)),
        )

    async def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]:
        behavior = MockBehavior.parse(req.model)
        await self._preflight(behavior, timeout)
        tokens, finish = self._output(behavior, req)
        response_id = f"mock-{uuid7()}"
        for i, token in enumerate(tokens):
            if behavior.abort_after is not None and i >= behavior.abort_after:
                raise self.error(
                    ProviderErrorKind.CONNECTION, "injected stream abort", possibly_billed=True
                )
            if i and behavior.per_token_s:
                await asyncio.sleep(behavior.per_token_s)
            yield StreamDelta(token if i < len(tokens) - 1 else token.rstrip())
        usage = self._usage(behavior, req, len(tokens))
        if usage is not None:
            yield StreamUsage(usage)
        yield StreamFinish(finish, response_id, req.model)


_TAG = re.compile(r"<(reference|answer)>\n?(.*?)\n?</\1>", re.DOTALL)


def _mock_verdict(prompt: str) -> str:
    parts = {m.group(1): m.group(2) for m in _TAG.finditer(prompt)}
    answer = " ".join(parts.get("answer", "").casefold().split())
    reference = parts.get("reference")
    if reference is None:
        score, why = 3, "no reference to compare against"
    elif " ".join(reference.casefold().split()) in answer:
        score, why = 5, "the answer contains the reference"
    else:
        score, why = 1, "the answer does not contain the reference"
    return json.dumps({"score": score, "rationale": f"mock judge: {why}"})

"""OpenAI Chat Completions adapter, usable for any OpenAI-compatible endpoint (ADR-0002).

Groq, Together, vLLM, Ollama and similar servers can reuse ``OpenAICompatibleProvider`` with a
different ``name``/``base_url``. Servers that only understand the legacy ``max_tokens`` field set
``options={"max_tokens_field": "max_tokens"}``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import BaseLLMProvider, JSONDict, error_body
from app.providers.errors import ProviderError, ProviderErrorKind, kind_from_status
from app.providers.http import ProviderTimeout, parse_retry_after
from app.providers.schemas import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    FinishReason,
    ImagePart,
    ProviderModelInfo,
    StreamDelta,
    StreamEvent,
    StreamFinish,
    StreamUsage,
    Usage,
)

_FINISH = {
    "stop": FinishReason.STOP,
    "length": FinishReason.LENGTH,
    "content_filter": FinishReason.CONTENT_FILTER,
    "tool_calls": FinishReason.TOOL_CALLS,
    "function_call": FinishReason.TOOL_CALLS,
}


def _message(msg: ChatMessage) -> JSONDict:
    out: JSONDict = {"role": msg.role}
    if isinstance(msg.content, str):
        out["content"] = msg.content
    else:
        parts: list[JSONDict] = []
        for part in msg.content:
            if isinstance(part, ImagePart):
                image: JSONDict = {"url": part.image_url.url}
                if part.image_url.detail:
                    image["detail"] = part.image_url.detail
                parts.append({"type": "image_url", "image_url": image})
            else:
                parts.append({"type": "text", "text": part.text})
        out["content"] = parts
    if msg.name:
        out["name"] = msg.name
    return out


def _usage(raw: Any) -> Usage | None:
    if not isinstance(raw, dict) or "prompt_tokens" not in raw:
        return None
    prompt_details = raw.get("prompt_tokens_details") or {}
    completion_details = raw.get("completion_tokens_details") or {}
    return Usage(
        input_tokens=int(raw.get("prompt_tokens") or 0),
        output_tokens=int(raw.get("completion_tokens") or 0),
        cached_input_tokens=int(prompt_details.get("cached_tokens") or 0),
        reasoning_tokens=int(completion_details.get("reasoning_tokens") or 0),
    )


class OpenAICompatibleProvider(BaseLLMProvider):
    adapter = "openai_compatible"

    def build_body(self, req: ChatRequest, *, stream: bool) -> JSONDict:
        body: JSONDict = {"model": req.model, "messages": [_message(m) for m in req.messages]}
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.max_tokens is not None:
            body[self.config.options.get("max_tokens_field", "max_completion_tokens")] = (
                req.max_tokens
            )
        if req.stop:
            body["stop"] = req.stop
        if req.seed is not None:
            body["seed"] = req.seed
        if req.user:
            body["user"] = req.user
        if req.response_format is not None:
            body["response_format"] = req.response_format.model_dump(
                by_alias=True, exclude_none=True
            )
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        return body

    async def list_models(self) -> list[ProviderModelInfo]:
        body = await self.request_json("GET", "/models")
        data = body.get("data")
        if not isinstance(data, list):
            raise self.invalid_response("models list missing 'data'")
        return [
            ProviderModelInfo(id=str(m["id"]), provider=self.name)
            for m in data
            if isinstance(m, dict) and "id" in m
        ]

    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse:
        body = await self.request_json(
            "POST",
            "/chat/completions",
            json_body=self.build_body(req, stream=False),
            timeout=timeout,
        )
        try:
            choice = body["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
            finish = _FINISH.get(choice.get("finish_reason") or "", FinishReason.OTHER)
            if message.get("refusal"):
                content, finish = str(message["refusal"]), FinishReason.CONTENT_FILTER
            return ChatResponse(
                id=str(body.get("id", "")),
                provider=self.name,
                model=str(body.get("model", req.model)),
                content=str(content),
                finish_reason=finish,
                usage=_usage(body.get("usage")),
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise self.invalid_response(f"unexpected response shape ({exc!r})") from exc

    async def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]:
        finish: StreamFinish | None = None
        usage: Usage | None = None
        response_id: str | None = None
        done = False
        async with self.open_sse(
            "/chat/completions", json_body=self.build_body(req, stream=True), timeout=timeout
        ) as events:
            async for event in events:
                if event.data.strip() == "[DONE]":
                    done = True
                    break
                chunk = self.parse_event_json(event)
                if "error" in chunk:
                    raise self._error_from_payload(chunk, status=None)
                response_id = response_id or chunk.get("id")
                usage = _usage(chunk.get("usage")) or usage
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                try:
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                except (AttributeError, TypeError) as exc:
                    raise self.invalid_response("malformed stream chunk") from exc
                if delta.get("content"):
                    yield StreamDelta(str(delta["content"]))
                if delta.get("refusal"):
                    yield StreamDelta(str(delta["refusal"]))
                    finish = StreamFinish(
                        FinishReason.CONTENT_FILTER, response_id, chunk.get("model")
                    )
                elif choice.get("finish_reason"):
                    finish = StreamFinish(
                        _FINISH.get(choice["finish_reason"], FinishReason.OTHER),
                        response_id,
                        chunk.get("model"),
                    )
        if not done and finish is None:
            raise self.error(
                ProviderErrorKind.CONNECTION, "stream ended prematurely", possibly_billed=True
            )
        if usage is not None:
            yield StreamUsage(usage)
        yield finish or StreamFinish(FinishReason.OTHER, response_id)

    def _error_from_payload(self, body: JSONDict, *, status: int | None) -> ProviderError:
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        assert isinstance(err, dict)
        code = str(err.get("code") or "") or None
        etype = str(err.get("type") or "") or None
        message = str(err.get("message") or "")
        kind = kind_from_status(status) if status is not None else ProviderErrorKind.SERVER_ERROR
        if code == "context_length_exceeded":
            kind = ProviderErrorKind.CONTEXT_LENGTH
        elif code in ("content_filter", "content_policy_violation"):
            kind = ProviderErrorKind.CONTENT_FILTER
        elif code == "insufficient_quota" or etype == "insufficient_quota":
            kind = ProviderErrorKind.QUOTA_EXCEEDED
        elif code == "model_not_found":
            kind = ProviderErrorKind.NOT_FOUND
        elif code == "rate_limit_exceeded":
            kind = ProviderErrorKind.RATE_LIMITED
        elif status is None and etype == "server_error":
            kind = ProviderErrorKind.SERVER_ERROR
        return self.error(kind, message, status_code=status, provider_code=code or etype)

    def normalize_error(self, response: httpx.Response) -> ProviderError:
        err = self._error_from_payload(error_body(response), status=response.status_code)
        err.retry_after_s = parse_retry_after(response.headers)
        return err


class OpenAIProvider(OpenAICompatibleProvider):
    adapter = "openai"

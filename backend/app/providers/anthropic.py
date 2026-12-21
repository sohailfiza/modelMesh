"""Anthropic Messages API adapter (``POST /v1/messages``)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import BaseLLMProvider, JSONDict, error_body, parse_data_uri
from app.providers.errors import ProviderError, ProviderErrorKind, kind_from_status
from app.providers.http import ProviderTimeout, parse_retry_after
from app.providers.schemas import (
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
    "end_turn": FinishReason.STOP,
    "stop_sequence": FinishReason.STOP,
    "max_tokens": FinishReason.LENGTH,
    "tool_use": FinishReason.TOOL_CALLS,
    "refusal": FinishReason.CONTENT_FILTER,
}
_ERROR_TYPES = {
    "authentication_error": ProviderErrorKind.AUTHENTICATION,
    "permission_error": ProviderErrorKind.AUTHENTICATION,
    "not_found_error": ProviderErrorKind.NOT_FOUND,
    "rate_limit_error": ProviderErrorKind.RATE_LIMITED,
    "overloaded_error": ProviderErrorKind.OVERLOADED,
    "api_error": ProviderErrorKind.SERVER_ERROR,
    "timeout_error": ProviderErrorKind.TIMEOUT,
    "billing_error": ProviderErrorKind.QUOTA_EXCEEDED,
    "request_too_large": ProviderErrorKind.INVALID_REQUEST,
}
_JSON_INSTRUCTION = (
    "Respond with a single valid JSON value and nothing else: no prose, no markdown fences."
)


def _usage(raw: Any) -> Usage | None:
    """Anthropic reports uncached input separately from cache reads/writes; sum for the total."""
    if not isinstance(raw, dict):
        return None
    uncached = int(raw.get("input_tokens") or 0)
    cache_read = int(raw.get("cache_read_input_tokens") or 0)
    cache_write = int(raw.get("cache_creation_input_tokens") or 0)
    return Usage(
        input_tokens=uncached + cache_read + cache_write,
        output_tokens=int(raw.get("output_tokens") or 0),
        cached_input_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


class AnthropicProvider(BaseLLMProvider):
    adapter = "anthropic"

    def _content(self, req: ChatRequest, index: int) -> list[JSONDict]:
        msg = req.messages[index]
        if isinstance(msg.content, str):
            return [{"type": "text", "text": msg.content}]
        blocks: list[JSONDict] = []
        for part in msg.content:
            if isinstance(part, ImagePart):
                data_uri = parse_data_uri(part.image_url.url)
                if data_uri is not None:
                    mime, data = data_uri
                    source: JSONDict = {"type": "base64", "media_type": mime, "data": data}
                elif part.image_url.url.startswith("https://"):
                    source = {"type": "url", "url": part.image_url.url}
                else:
                    raise self.error(
                        ProviderErrorKind.INVALID_REQUEST,
                        "images must be https URLs or base64 data URIs",
                    )
                blocks.append({"type": "image", "source": source})
            else:
                blocks.append({"type": "text", "text": part.text})
        return blocks

    def build_body(self, req: ChatRequest, *, stream: bool) -> JSONDict:
        system: list[str] = []
        messages: list[JSONDict] = []
        for i, msg in enumerate(req.messages):
            if msg.role in ("system", "developer"):
                system.append(msg.text())
                continue
            blocks = self._content(req, i)
            if messages and messages[-1]["role"] == msg.role:
                messages[-1]["content"].extend(blocks)  # Anthropic expects alternating roles
            else:
                messages.append({"role": msg.role, "content": blocks})
        if not messages:
            raise self.error(
                ProviderErrorKind.INVALID_REQUEST,
                "at least one user or assistant message is required",
            )
        if req.wants_json():
            # Emulated JSON mode: instruction only. Validity is checked by callers that need it.
            instruction = _JSON_INSTRUCTION
            fmt = req.response_format
            if fmt is not None and fmt.json_schema is not None:
                instruction += " The JSON must conform to this JSON Schema: " + json.dumps(
                    fmt.json_schema.json_schema, separators=(",", ":")
                )
            system.append(instruction)

        body: JSONDict = {
            "model": req.model,
            "messages": messages,
            "max_tokens": req.max_tokens or self.config.default_max_tokens,
        }
        if system:
            body["system"] = "\n\n".join(system)
        if req.temperature is not None:
            # Anthropic's range is 0..1; values above are rejected by the API as invalid requests.
            body["temperature"] = req.temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop:
            body["stop_sequences"] = req.stop
        if req.user:
            body["metadata"] = {"user_id": req.user}
        if stream:
            body["stream"] = True
        return body

    async def list_models(self) -> list[ProviderModelInfo]:
        body = await self.request_json("GET", "/v1/models", params={"limit": "1000"})
        data = body.get("data")
        if not isinstance(data, list):
            raise self.invalid_response("models list missing 'data'")
        return [
            ProviderModelInfo(
                id=str(m["id"]), provider=self.name, display_name=m.get("display_name")
            )
            for m in data
            if isinstance(m, dict) and "id" in m
        ]

    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse:
        body = await self.request_json(
            "POST", "/v1/messages", json_body=self.build_body(req, stream=False), timeout=timeout
        )
        try:
            blocks = body["content"]
            text = "".join(
                str(b.get("text", ""))
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            return ChatResponse(
                id=str(body.get("id", "")),
                provider=self.name,
                model=str(body.get("model", req.model)),
                content=text,
                finish_reason=_FINISH.get(body.get("stop_reason") or "", FinishReason.OTHER),
                usage=_usage(body.get("usage")),
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise self.invalid_response(f"unexpected response shape ({exc!r})") from exc

    async def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]:
        response_id: str | None = None
        model: str | None = None
        start_usage: JSONDict = {}
        output_tokens = 0
        finish: FinishReason | None = None
        stopped = False
        async with self.open_sse(
            "/v1/messages", json_body=self.build_body(req, stream=True), timeout=timeout
        ) as events:
            async for event in events:
                if event.event == "ping":
                    continue
                payload = self.parse_event_json(event)
                kind = payload.get("type", event.event)
                if kind == "error":
                    raise self._error_from_payload(payload, status=None)
                if kind == "message_start":
                    message = payload.get("message") or {}
                    response_id, model = message.get("id"), message.get("model")
                    start_usage = message.get("usage") or {}
                    output_tokens = int(start_usage.get("output_tokens") or 0)
                elif kind == "content_block_delta":
                    delta = payload.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield StreamDelta(str(delta["text"]))
                elif kind == "message_delta":
                    delta = payload.get("delta") or {}
                    if delta.get("stop_reason"):
                        finish = _FINISH.get(delta["stop_reason"], FinishReason.OTHER)
                    usage = payload.get("usage") or {}
                    # Counts in message_delta are cumulative; newer API versions may also
                    # restate input/cache counts here.
                    output_tokens = max(output_tokens, int(usage.get("output_tokens") or 0))
                    for key in (
                        "input_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    ):
                        if usage.get(key) is not None:
                            start_usage[key] = usage[key]
                elif kind == "message_stop":
                    stopped = True
                    break
        if not stopped:
            raise self.error(
                ProviderErrorKind.CONNECTION, "stream ended prematurely", possibly_billed=True
            )
        usage_obj = _usage({**start_usage, "output_tokens": output_tokens})
        if usage_obj is not None:
            yield StreamUsage(usage_obj)
        yield StreamFinish(finish or FinishReason.OTHER, response_id, model)

    def _error_from_payload(self, body: JSONDict, *, status: int | None) -> ProviderError:
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        assert isinstance(err, dict)
        etype = str(err.get("type") or "") or None
        message = str(err.get("message") or "")
        kind = kind_from_status(status) if status is not None else ProviderErrorKind.SERVER_ERROR
        if etype in _ERROR_TYPES:
            kind = _ERROR_TYPES[etype]
        if etype == "invalid_request_error":
            lowered = message.lower()
            if "prompt is too long" in lowered or "context window" in lowered:
                kind = ProviderErrorKind.CONTEXT_LENGTH
            else:
                kind = ProviderErrorKind.INVALID_REQUEST
        return self.error(kind, message, status_code=status, provider_code=etype)

    def normalize_error(self, response: httpx.Response) -> ProviderError:
        err = self._error_from_payload(error_body(response), status=response.status_code)
        err.retry_after_s = parse_retry_after(response.headers)
        return err

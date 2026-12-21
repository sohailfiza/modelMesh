"""Google Gemini adapter (Generative Language API, ``v1beta``, API-key auth)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import BaseLLMProvider, JSONDict, error_body, parse_data_uri
from app.providers.errors import ProviderError, ProviderErrorKind, kind_from_status
from app.providers.http import ProviderTimeout, parse_duration, parse_retry_after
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
    "STOP": FinishReason.STOP,
    "MAX_TOKENS": FinishReason.LENGTH,
    "SAFETY": FinishReason.CONTENT_FILTER,
    "RECITATION": FinishReason.CONTENT_FILTER,
    "BLOCKLIST": FinishReason.CONTENT_FILTER,
    "PROHIBITED_CONTENT": FinishReason.CONTENT_FILTER,
    "SPII": FinishReason.CONTENT_FILTER,
    "IMAGE_SAFETY": FinishReason.CONTENT_FILTER,
}
_STATUS = {
    "INVALID_ARGUMENT": ProviderErrorKind.INVALID_REQUEST,
    "FAILED_PRECONDITION": ProviderErrorKind.INVALID_REQUEST,
    "OUT_OF_RANGE": ProviderErrorKind.INVALID_REQUEST,
    "UNAUTHENTICATED": ProviderErrorKind.AUTHENTICATION,
    "PERMISSION_DENIED": ProviderErrorKind.AUTHENTICATION,
    "NOT_FOUND": ProviderErrorKind.NOT_FOUND,
    "RESOURCE_EXHAUSTED": ProviderErrorKind.RATE_LIMITED,
    "INTERNAL": ProviderErrorKind.SERVER_ERROR,
    "UNKNOWN": ProviderErrorKind.SERVER_ERROR,
    "UNAVAILABLE": ProviderErrorKind.OVERLOADED,
    "DEADLINE_EXCEEDED": ProviderErrorKind.TIMEOUT,
}


def _model_path(model: str) -> str:
    return model if model.startswith("models/") else f"models/{model}"


def _usage(raw: Any) -> Usage | None:
    if not isinstance(raw, dict) or "promptTokenCount" not in raw:
        return None
    thoughts = int(raw.get("thoughtsTokenCount") or 0)
    return Usage(
        input_tokens=int(raw.get("promptTokenCount") or 0)
        + int(raw.get("toolUsePromptTokenCount") or 0),
        # Thinking tokens are billed as output.
        output_tokens=int(raw.get("candidatesTokenCount") or 0) + thoughts,
        cached_input_tokens=int(raw.get("cachedContentTokenCount") or 0),
        reasoning_tokens=thoughts,
    )


def _candidate_text(candidate: JSONDict) -> str:
    parts = (candidate.get("content") or {}).get("parts") or []
    return "".join(
        str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")
    )


class GeminiProvider(BaseLLMProvider):
    adapter = "gemini"

    def _parts(self, req: ChatRequest, index: int) -> list[JSONDict]:
        msg = req.messages[index]
        if isinstance(msg.content, str):
            return [{"text": msg.content}]
        parts: list[JSONDict] = []
        for part in msg.content:
            if isinstance(part, ImagePart):
                data_uri = parse_data_uri(part.image_url.url)
                if data_uri is None:
                    raise self.error(
                        ProviderErrorKind.INVALID_REQUEST,
                        "Gemini adapter accepts images as base64 data URIs only",
                    )
                mime, data = data_uri
                parts.append({"inlineData": {"mimeType": mime, "data": data}})
            else:
                parts.append({"text": part.text})
        return parts

    def build_body(self, req: ChatRequest) -> JSONDict:
        system: list[str] = []
        contents: list[JSONDict] = []
        for i, msg in enumerate(req.messages):
            if msg.role in ("system", "developer"):
                system.append(msg.text())
                continue
            role = "model" if msg.role == "assistant" else "user"
            parts = self._parts(req, i)
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})
        if not contents:
            raise self.error(
                ProviderErrorKind.INVALID_REQUEST,
                "at least one user or assistant message is required",
            )
        config: JSONDict = {}
        if req.temperature is not None:
            config["temperature"] = req.temperature
        if req.top_p is not None:
            config["topP"] = req.top_p
        if req.max_tokens is not None:
            config["maxOutputTokens"] = req.max_tokens
        if req.stop:
            config["stopSequences"] = req.stop
        if req.seed is not None:
            config["seed"] = req.seed
        if req.wants_json():
            config["responseMimeType"] = "application/json"
            fmt = req.response_format
            if fmt is not None and fmt.json_schema is not None:
                config["responseJsonSchema"] = fmt.json_schema.json_schema
        body: JSONDict = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
        if config:
            body["generationConfig"] = config
        return body

    async def list_models(self) -> list[ProviderModelInfo]:
        models: list[ProviderModelInfo] = []
        page_token: str | None = None
        for _ in range(20):  # hard cap on pagination
            params = {"pageSize": "1000"}
            if page_token:
                params["pageToken"] = page_token
            body = await self.request_json("GET", "/models", params=params)
            for m in body.get("models") or []:
                if not isinstance(m, dict) or "generateContent" not in (
                    m.get("supportedGenerationMethods") or []
                ):
                    continue
                models.append(
                    ProviderModelInfo(
                        id=str(m.get("name", "")).removeprefix("models/"),
                        provider=self.name,
                        display_name=m.get("displayName"),
                        context_window=m.get("inputTokenLimit"),
                        max_output_tokens=m.get("outputTokenLimit"),
                    )
                )
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return models

    def _parse(self, body: JSONDict, req: ChatRequest) -> ChatResponse:
        try:
            candidates = body.get("candidates") or []
            usage = _usage(body.get("usageMetadata"))
            if not candidates:
                feedback = body.get("promptFeedback") or {}
                if feedback.get("blockReason"):
                    return ChatResponse(
                        id=str(body.get("responseId", "")),
                        provider=self.name,
                        model=str(body.get("modelVersion", req.model)),
                        content="",
                        finish_reason=FinishReason.CONTENT_FILTER,
                        usage=usage,
                    )
                raise self.invalid_response("response has no candidates")
            candidate = candidates[0]
            return ChatResponse(
                id=str(body.get("responseId", "")),
                provider=self.name,
                model=str(body.get("modelVersion", req.model)),
                content=_candidate_text(candidate),
                finish_reason=_FINISH.get(candidate.get("finishReason") or "", FinishReason.OTHER),
                usage=usage,
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise self.invalid_response(f"unexpected response shape ({exc!r})") from exc

    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse:
        body = await self.request_json(
            "POST",
            f"/{_model_path(req.model)}:generateContent",
            json_body=self.build_body(req),
            timeout=timeout,
        )
        return self._parse(body, req)

    async def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]:
        usage: Usage | None = None
        finish: FinishReason | None = None
        response_id: str | None = None
        model: str | None = None
        async with self.open_sse(
            f"/{_model_path(req.model)}:streamGenerateContent",
            json_body=self.build_body(req),
            params={"alt": "sse"},
            timeout=timeout,
        ) as events:
            async for event in events:
                chunk = self.parse_event_json(event)
                if "error" in chunk:
                    raise self._error_from_payload(chunk, status=None)
                response_id = response_id or chunk.get("responseId")
                model = model or chunk.get("modelVersion")
                usage = _usage(chunk.get("usageMetadata")) or usage
                candidates = chunk.get("candidates") or []
                if not candidates:
                    if (chunk.get("promptFeedback") or {}).get("blockReason"):
                        finish = FinishReason.CONTENT_FILTER
                    continue
                candidate = candidates[0]
                if not isinstance(candidate, dict):
                    raise self.invalid_response("malformed stream chunk")
                text = _candidate_text(candidate)
                if text:
                    yield StreamDelta(text)
                if candidate.get("finishReason"):
                    finish = _FINISH.get(candidate["finishReason"], FinishReason.OTHER)
        if finish is None:
            # Gemini streams have no terminator event; a finishReason marks completion.
            raise self.error(
                ProviderErrorKind.CONNECTION, "stream ended prematurely", possibly_billed=True
            )
        if usage is not None:
            yield StreamUsage(usage)
        yield StreamFinish(finish, response_id, model)

    def _error_from_payload(self, body: JSONDict, *, status: int | None) -> ProviderError:
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        assert isinstance(err, dict)
        gstatus = str(err.get("status") or "") or None
        message = str(err.get("message") or "")
        code = err.get("code")
        http_status = status if status is not None else (code if isinstance(code, int) else None)
        kind = (
            kind_from_status(http_status)
            if http_status is not None
            else ProviderErrorKind.SERVER_ERROR
        )
        if gstatus in _STATUS:
            kind = _STATUS[gstatus]
        retry_after: float | None = None
        for detail in err.get("details") or []:
            if not isinstance(detail, dict):
                continue
            dtype = str(detail.get("@type", ""))
            if dtype.endswith("google.rpc.ErrorInfo") and detail.get("reason") == "API_KEY_INVALID":
                kind = ProviderErrorKind.AUTHENTICATION
            elif dtype.endswith("google.rpc.RetryInfo"):
                retry_after = parse_duration(detail.get("retryDelay"))
            elif dtype.endswith("google.rpc.QuotaFailure"):
                ids = [str(v.get("quotaId", "")) for v in detail.get("violations") or []]
                if any("PerDay" in i for i in ids):
                    kind = ProviderErrorKind.QUOTA_EXCEEDED
        if (
            kind is ProviderErrorKind.INVALID_REQUEST
            and "token" in message.lower()
            and ("exceed" in message.lower() or "too long" in message.lower())
        ):
            kind = ProviderErrorKind.CONTEXT_LENGTH
        return self.error(
            kind, message, status_code=http_status, provider_code=gstatus, retry_after_s=retry_after
        )

    def normalize_error(self, response: httpx.Response) -> ProviderError:
        err = self._error_from_payload(error_body(response), status=response.status_code)
        if err.retry_after_s is None:
            err.retry_after_s = parse_retry_after(response.headers)
        return err

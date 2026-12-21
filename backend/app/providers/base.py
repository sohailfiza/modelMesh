"""Provider adapter interface and the shared request plumbing (LLD §3.2).

Adapters only translate between the canonical schema and a vendor's wire format. Retries,
circuit breaking, fallback and accounting live outside adapters, in the reliability engine.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, ClassVar

import httpx

from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.http import ProviderTimeout, SSEEvent, iter_sse, transport_error
from app.providers.schemas import ChatRequest, ChatResponse, ProviderModelInfo, StreamEvent

JSONDict = dict[str, Any]


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Provider-specific configuration. Secrets live only in the injected HTTP client headers."""

    name: str
    base_url: str = ""
    default_max_tokens: int = 4096
    options: Mapping[str, Any] = field(default_factory=dict)


class BaseLLMProvider(ABC):
    adapter: ClassVar[str]

    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient | None) -> None:
        self.config = config
        self._client = client

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError(f"provider {self.name} has no HTTP client")
        return self._client

    # --- Interface ------------------------------------------------------------------------

    @abstractmethod
    async def list_models(self) -> list[ProviderModelInfo]: ...

    @abstractmethod
    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse: ...

    @abstractmethod
    def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]: ...

    @abstractmethod
    def normalize_error(self, response: httpx.Response) -> ProviderError:
        """Map a non-2xx HTTP response (body already read) to a ProviderError."""

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    # --- Shared helpers -------------------------------------------------------------------

    def error(self, kind: ProviderErrorKind, message: str, **kw: Any) -> ProviderError:
        return ProviderError(kind, provider=self.name, message=message, **kw)

    def invalid_response(self, message: str) -> ProviderError:
        return self.error(ProviderErrorKind.INVALID_RESPONSE, message, possibly_billed=True)

    @staticmethod
    def _timeout_kw(timeout: ProviderTimeout | None) -> dict[str, Any]:
        return {"timeout": timeout.to_httpx()} if timeout is not None else {}

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: JSONDict | None = None,
        params: Mapping[str, str] | None = None,
        timeout: ProviderTimeout | None = None,
    ) -> JSONDict:
        try:
            response = await self.client.request(
                method, url, json=json_body, params=params, **self._timeout_kw(timeout)
            )
        except httpx.HTTPError as exc:
            raise transport_error(exc, self.name) from exc
        if not response.is_success:
            raise self.normalize_error(response)
        try:
            body = response.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise self.invalid_response("response body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise self.invalid_response("response body is not a JSON object")
        return body

    @asynccontextmanager
    async def open_sse(
        self,
        url: str,
        *,
        json_body: JSONDict,
        params: Mapping[str, str] | None = None,
        timeout: ProviderTimeout | None = None,
    ) -> AsyncIterator[AsyncIterator[SSEEvent]]:
        """Open a streaming POST and yield its SSE events.

        Non-2xx responses are read and normalized before any event is yielded, so the caller can
        still retry or fall back. Transport errors mid-stream become ProviderErrors.
        """
        request = self.client.build_request(
            "POST", url, json=json_body, params=params, **self._timeout_kw(timeout)
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise transport_error(exc, self.name) from exc
        try:
            if not response.is_success:
                try:
                    await response.aread()
                except httpx.HTTPError as exc:
                    raise transport_error(exc, self.name) from exc
                raise self.normalize_error(response)
            yield self._guarded_events(response)
        finally:
            await response.aclose()

    async def _guarded_events(self, response: httpx.Response) -> AsyncIterator[SSEEvent]:
        try:
            async for event in iter_sse(response.aiter_lines()):
                yield event
        except httpx.HTTPError as exc:
            raise transport_error(exc, self.name) from exc

    def parse_event_json(self, event: SSEEvent) -> JSONDict:
        try:
            body = json.loads(event.data)
        except json.JSONDecodeError as exc:
            raise self.invalid_response("stream chunk is not valid JSON") from exc
        if not isinstance(body, dict):
            raise self.invalid_response("stream chunk is not a JSON object")
        return body


def error_body(response: httpx.Response) -> JSONDict:
    """Best-effort JSON error body (empty dict if absent or malformed)."""
    try:
        body = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError, httpx.ResponseNotRead):
        return {}
    return body if isinstance(body, dict) else {}


def parse_data_uri(url: str) -> tuple[str, str] | None:
    """Split ``data:<mime>;base64,<data>`` into (mime, data). Returns None for other URLs."""
    if not url.startswith("data:"):
        return None
    header, _, data = url[5:].partition(",")
    mime, _, encoding = header.partition(";")
    if encoding != "base64" or not mime or not data:
        return None
    return mime, data

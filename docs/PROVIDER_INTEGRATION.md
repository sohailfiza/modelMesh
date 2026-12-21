# Provider Integration Guide

Status: **Implemented** for OpenAI, Anthropic, Gemini and the mock provider (Phase 2).
Routing, retries, circuit breakers and fallback sit on top of this layer and are added in Phase 3.

## 1. Where the layer sits

```mermaid
flowchart LR
    GW[Gateway / Evaluation runner] -->|ChatRequest| REG[ProviderRegistry]
    REG --> OA[OpenAIProvider]
    REG --> AN[AnthropicProvider]
    REG --> GE[GeminiProvider]
    REG --> MO[MockProvider]
    OA & AN & GE -->|httpx, no vendor SDK| NET[(Vendor HTTPS APIs)]
    OA & AN & GE & MO -->|ChatResponse / StreamEvent / ProviderError| GW
```

Callers depend only on `BaseLLMProvider` and the canonical types in `app/providers/schemas.py`.
No code outside `app/providers/` imports a concrete adapter.

| File | Role |
|---|---|
| `schemas.py` | Canonical `ChatRequest` (Pydantic), `ChatResponse`, `Usage`, `StreamEvent` and `StreamAccumulator` (dataclasses) |
| `errors.py` | `ProviderErrorKind`, the retry/fallback/breaker policy table, `ProviderError`, and message redaction |
| `http.py` | Client construction (`follow_redirects=False`), `ProviderTimeout`, Retry-After parsing, the SSE parser, and transport-error mapping |
| `base.py` | `BaseLLMProvider` plus shared helpers: `request_json`, `open_sse`, the stream guard, and data-URI parsing |
| `openai.py`, `anthropic.py`, `gemini.py`, `mock.py` | Adapters |
| `registry.py` | Builds the enabled adapters from settings and owns their HTTP clients |

## 2. The contract

```python
class BaseLLMProvider(ABC):
    name: ClassVar[str]
    async def list_models(self) -> list[ProviderModelInfo]
    async def complete(self, req: ChatRequest, *, timeout: ProviderTimeout | None = None) -> ChatResponse
    def stream(self, req: ChatRequest, *, timeout: ProviderTimeout | None = None) -> AsyncIterator[StreamEvent]
    def normalize_error(self, response: httpx.Response) -> ProviderError
```

Every adapter guarantees the following:

1. **Only `ProviderError` escapes.** Vendor HTTP errors, transport failures, timeouts, malformed
   JSON and unexpected shapes are all normalized. Error messages are redacted and truncated to 300
   characters.
2. **Streams fail before yielding when the request fails.** A non-2xx response raises before the
   first event. That lets the gateway still retry or fall back, because nothing has been sent to
   the client yet.
3. **Usage means the same thing everywhere.** `input_tokens` is the total prompt size, including
   cached reads and cache writes. `output_tokens` includes reasoning or thinking tokens. `usage`
   is `None` when the vendor reported nothing; the gateway then estimates.
4. **Streams end with a finish event.** A stream that stops without its terminal marker raises
   `CONNECTION`. A truncated stream is never reported as a successful one.
5. **Redirects are never followed.** This guards against SSRF through a misconfigured base URL.

## 3. Error classification

| Kind | Typical source | Retry | Fallback | Trips breaker |
|---|---|---|---|---|
| RATE_LIMITED | 429 | yes, honoring Retry-After | yes | yes |
| QUOTA_EXCEEDED | OpenAI `insufficient_quota`, Gemini per-day quota | no | yes | yes |
| OVERLOADED | 503, Anthropic 529 / `overloaded_error` | yes | yes | yes |
| SERVER_ERROR | 500 / 502 / 504 | yes | yes | yes |
| TIMEOUT | connect, read, write or pool timeout | yes | yes | yes |
| CONNECTION | DNS, TLS, reset, truncated stream | yes | yes | yes |
| AUTHENTICATION | 401 / 403 | no | yes | no |
| CONTEXT_LENGTH | prompt too long | no | yes (larger model only) | no |
| CONTENT_FILTER | vendor safety block | no | no | no |
| INVALID_REQUEST | other 4xx | no | no | no |
| INVALID_RESPONSE | unparseable body, unexpected 3xx | yes | yes | yes |
| NOT_FOUND | unknown model | no | yes | no |

`ProviderError.possibly_billed` is set for read timeouts, because the vendor may already have
generated, and billed, the response.

Retry-After sources, in order: `retry-after-ms`, then `retry-after` (seconds or an HTTP date),
then Gemini's `RetryInfo.retryDelay`. Values are capped at one hour.

## 4. Vendor notes

These follow each vendor's public documentation, checked on 2026-12-22. Test payloads are written
by hand from those documents, not recorded from live traffic.

**OpenAI** (`POST {base}/chat/completions`)
- The output limit is sent as `max_completion_tokens`. For older OpenAI-compatible servers (vLLM,
  Together and similar), set `options["max_tokens_field"] = "max_tokens"`.
- Streaming sends `stream_options.include_usage`, so the last chunk carries usage.
- A `refusal` message becomes a `CONTENT_FILTER` finish.
- The `OpenAICompatibleProvider` base class is the extension point for OpenAI-compatible endpoints.

**Anthropic** (`POST {base}/v1/messages`)
- `system` and `developer` messages are joined into the top-level `system` field. Consecutive
  messages with the same role are merged.
- `max_tokens` is required by the API. It defaults to `ANTHROPIC_DEFAULT_MAX_TOKENS` (4096) until
  the model registry, added in Phase 3, supplies a per-model default.
- JSON mode is emulated with an appended system instruction. The gateway or evaluator validates
  the output; the vendor does not guarantee it.
- Usage in `message_delta` is cumulative. Total input is `input_tokens` +
  `cache_read_input_tokens` + `cache_creation_input_tokens`.
- An `event: error` inside an HTTP-200 stream, such as `overloaded_error`, is normalized.

**Gemini** (`POST {base}/models/{model}:generateContent`, `:streamGenerateContent?alt=sse`)
- `assistant` becomes `model`. System messages become `systemInstruction`.
- JSON mode uses `responseMimeType: application/json`. JSON-schema mode adds `responseJsonSchema`.
- Parts marked `thought` are excluded from the content. `thoughtsTokenCount` is counted as output.
- `promptFeedback.blockReason` returns a `CONTENT_FILTER` response with empty content.
- Images are accepted only as `data:` URIs. Remote URLs would need a fetch, which is an SSRF risk.

## 5. Configuration

| Variable | Default | Notes |
|---|---|---|
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` | unset | A provider is enabled only when its key is set |
| `*_BASE_URL` | vendor URL | Point at a proxy or a compatible server |
| `OPENAI_ORGANIZATION`, `OPENAI_PROJECT` | unset | Sent as headers when set |
| `ANTHROPIC_VERSION` | `2023-06-01` | `anthropic-version` header |
| `MOCK_PROVIDER_ENABLED` | unset = on unless `ENV=prod` | |
| `PROVIDER_{CONNECT,READ,WRITE,POOL}_TIMEOUT_S` | 5 / 120 / 30 / 5 | |
| `PROVIDER_MAX_CONNECTIONS`, `PROVIDER_MAX_KEEPALIVE_CONNECTIONS` | 100 / 20 | Per provider |

`GET /ready` lists the configured providers. It never calls them; readiness must not spend money.

## 6. Adding a provider

1. Create `app/providers/<name>.py` with a subclass of `BaseLLMProvider`. For an
   OpenAI-compatible API, subclass `OpenAICompatibleProvider` and override only what differs.
2. Implement `build_body` / `complete` / `stream` with the shared helpers: `self.request_json(...)`
   for JSON calls, and `async with self.open_sse(...)` plus `iter_sse` for streams. This gives you
   timeout mapping, non-2xx normalization and stream guarding without writing them yourself.
3. Implement `normalize_error(response)`. Map the vendor's error codes to `ProviderErrorKind` and
   fall back to `kind_from_status`.
4. Add settings fields and register the adapter in `ProviderRegistry.from_settings`.
5. Add `tests/unit/providers/test_<name>.py` with `respx` fixtures. Cover the request mapping,
   success, the stream, every error mapping, a malformed body and a truncated stream.
6. Add a row to `tests/live/test_providers_live.py`.

## 7. Testing

- **Unit, run in CI:** `uv run pytest tests/unit/providers`. Vendor HTTP is mocked with `respx`;
  no network calls are made.
- **Live, opt-in, costs money:** excluded by default. To run it:

  ```bash
  OPENAI_API_KEY=... LIVE_OPENAI_MODEL=<model> uv run pytest -m live tests/live
  ```

  Each provider sends one request with at most 16 output tokens. A provider is skipped when its
  key or model variable is missing.

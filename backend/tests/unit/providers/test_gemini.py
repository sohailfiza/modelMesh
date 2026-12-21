import json

import pytest
import respx

from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.gemini import GeminiProvider
from app.providers.schemas import FinishReason
from tests.unit.providers.conftest import GEMINI_URL
from tests.unit.providers.helpers import collect, request, sse, sse_response

RESPONSE = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [{"text": "thinking...", "thought": True}, {"text": "Hello"}],
            },
            "finishReason": "STOP",
        }
    ],
    "usageMetadata": {
        "promptTokenCount": 12,
        "candidatesTokenCount": 3,
        "thoughtsTokenCount": 40,
        "cachedContentTokenCount": 4,
        "totalTokenCount": 55,
    },
    "modelVersion": "gemini-test-001",
    "responseId": "resp-1",
}
URL = f"{GEMINI_URL}/models/gemini-test:generateContent"


async def test_complete_translates_request_and_usage(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(URL).respond(json=RESPONSE)
    resp = await gemini.complete(
        request(
            model="gemini-test",
            messages=[
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": "Again"},
            ],
            temperature=0.1,
            top_p=0.9,
            max_tokens=64,
            stop=["END"],
            seed=3,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "o", "schema": {"type": "object"}},
            },
        )
    )
    req = route.calls.last.request
    assert req.headers["x-goog-api-key"] == "AIza-test"
    assert "key=" not in str(req.url)  # API key never goes in the URL (it would be logged)
    sent = json.loads(req.content)
    assert sent["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
    assert [c["role"] for c in sent["contents"]] == ["user", "model", "user"]
    assert sent["generationConfig"] == {
        "temperature": 0.1,
        "topP": 0.9,
        "maxOutputTokens": 64,
        "stopSequences": ["END"],
        "seed": 3,
        "responseMimeType": "application/json",
        "responseJsonSchema": {"type": "object"},
    }
    assert resp.content == "Hello"  # thought parts are excluded
    assert resp.model == "gemini-test-001"
    assert resp.usage is not None
    assert resp.usage.output_tokens == 43  # thinking tokens are billed as output
    assert resp.usage.reasoning_tokens == 40
    assert resp.usage.cached_input_tokens == 4


async def test_models_prefix_is_not_doubled(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(URL).respond(json=RESPONSE)
    await gemini.complete(request(model="models/gemini-test"))
    assert route.called


async def test_inline_images_and_url_rejection(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(URL).respond(json=RESPONSE)
    image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBBB"}}
    await gemini.complete(
        request(model="gemini-test", messages=[{"role": "user", "content": [image]}])
    )
    part = json.loads(route.calls.last.request.content)["contents"][0]["parts"][0]
    assert part == {"inlineData": {"mimeType": "image/jpeg", "data": "BBBB"}}
    url_image = {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}
    with pytest.raises(ProviderError) as exc:
        await gemini.complete(
            request(model="gemini-test", messages=[{"role": "user", "content": [url_image]}])
        )
    assert exc.value.kind is ProviderErrorKind.INVALID_REQUEST


@pytest.mark.parametrize(
    ("reason", "finish"),
    [
        ("MAX_TOKENS", FinishReason.LENGTH),
        ("SAFETY", FinishReason.CONTENT_FILTER),
        ("OTHER", FinishReason.OTHER),
    ],
)
async def test_finish_reasons(
    gemini: GeminiProvider, mock_http: respx.MockRouter, reason: str, finish: FinishReason
) -> None:
    body = {**RESPONSE, "candidates": [{**RESPONSE["candidates"][0], "finishReason": reason}]}  # type: ignore[index]
    mock_http.post(URL).respond(json=body)
    assert (await gemini.complete(request(model="gemini-test"))).finish_reason is finish


async def test_blocked_prompt_returns_content_filter(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(URL).respond(
        json={"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 5}}
    )
    resp = await gemini.complete(request(model="gemini-test"))
    assert resp.finish_reason is FinishReason.CONTENT_FILTER
    assert resp.content == ""


async def test_no_candidates_without_block_is_invalid(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(URL).respond(json={"usageMetadata": {"promptTokenCount": 5}})
    with pytest.raises(ProviderError) as exc:
        await gemini.complete(request(model="gemini-test"))
    assert exc.value.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_stream(gemini: GeminiProvider, mock_http: respx.MockRouter) -> None:
    chunks = [
        {"candidates": [{"content": {"parts": [{"text": "Hel"}]}}], "responseId": "r1"},
        {
            "candidates": [{"content": {"parts": [{"text": "lo"}]}}],
            "usageMetadata": {"promptTokenCount": 3},
        },
        {
            "candidates": [{"content": {"parts": [{"text": "!"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 3},
        },
    ]
    route = mock_http.post(f"{GEMINI_URL}/models/gemini-test:streamGenerateContent").mock(
        return_value=sse_response(sse(*chunks))
    )
    acc = await collect(gemini, request(model="gemini-test"))
    assert route.calls.last.request.url.params["alt"] == "sse"
    assert acc.text == "Hello!"
    assert acc.finish_reason is FinishReason.STOP
    assert acc.usage is not None
    assert acc.usage.output_tokens == 3
    assert acc.response_id == "r1"


async def test_stream_without_finish_reason_raises(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    chunks = [{"candidates": [{"content": {"parts": [{"text": "Hel"}]}}]}]
    mock_http.post(f"{GEMINI_URL}/models/gemini-test:streamGenerateContent").mock(
        return_value=sse_response(sse(*chunks))
    )
    with pytest.raises(ProviderError) as exc:
        await collect(gemini, request(model="gemini-test"))
    assert exc.value.kind is ProviderErrorKind.CONNECTION


def _error(code: int, status: str, message: str = "x", details: list[dict] | None = None) -> dict:  # type: ignore[type-arg]
    return {"error": {"code": code, "status": status, "message": message, "details": details or []}}


@pytest.mark.parametrize(
    ("http", "body", "kind", "retry_after"),
    [
        (
            400,
            _error(
                400,
                "INVALID_ARGUMENT",
                "API key not valid",
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "API_KEY_INVALID",
                    }
                ],
            ),
            ProviderErrorKind.AUTHENTICATION,
            None,
        ),
        (
            400,
            _error(
                400,
                "INVALID_ARGUMENT",
                "The input token count (2000000) exceeds the maximum number of tokens"
                " allowed (1048576).",
            ),
            ProviderErrorKind.CONTEXT_LENGTH,
            None,
        ),
        (
            400,
            _error(400, "INVALID_ARGUMENT", "bad field"),
            ProviderErrorKind.INVALID_REQUEST,
            None,
        ),
        (403, _error(403, "PERMISSION_DENIED"), ProviderErrorKind.AUTHENTICATION, None),
        (404, _error(404, "NOT_FOUND"), ProviderErrorKind.NOT_FOUND, None),
        (
            429,
            _error(
                429,
                "RESOURCE_EXHAUSTED",
                "quota",
                [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"}],
            ),
            ProviderErrorKind.RATE_LIMITED,
            17.0,
        ),
        (
            429,
            _error(
                429,
                "RESOURCE_EXHAUSTED",
                "quota",
                [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}],
                    }
                ],
            ),
            ProviderErrorKind.QUOTA_EXCEEDED,
            None,
        ),
        (500, _error(500, "INTERNAL"), ProviderErrorKind.SERVER_ERROR, None),
        (
            503,
            _error(503, "UNAVAILABLE", "The model is overloaded"),
            ProviderErrorKind.OVERLOADED,
            None,
        ),
        (504, _error(504, "DEADLINE_EXCEEDED"), ProviderErrorKind.TIMEOUT, None),
    ],
)
async def test_error_normalization(
    gemini: GeminiProvider,
    mock_http: respx.MockRouter,
    http: int,
    body: dict,  # type: ignore[type-arg]
    kind: ProviderErrorKind,
    retry_after: float | None,
) -> None:
    mock_http.post(URL).respond(http, json=body)
    with pytest.raises(ProviderError) as exc:
        await gemini.complete(request(model="gemini-test"))
    assert exc.value.kind is kind
    assert exc.value.retry_after_s == retry_after


async def test_list_models_filters_and_paginates(
    gemini: GeminiProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.get(f"{GEMINI_URL}/models", params={"pageToken": "p2"}).respond(
        json={
            "models": [
                {"name": "models/gemini-b", "supportedGenerationMethods": ["generateContent"]}
            ]
        }
    )
    mock_http.get(f"{GEMINI_URL}/models").respond(
        json={
            "models": [
                {
                    "name": "models/gemini-a",
                    "displayName": "Gemini A",
                    "inputTokenLimit": 1048576,
                    "outputTokenLimit": 8192,
                    "supportedGenerationMethods": ["generateContent", "countTokens"],
                },
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
            ],
            "nextPageToken": "p2",
        }
    )
    models = await gemini.list_models()
    assert [m.id for m in models] == ["gemini-a", "gemini-b"]
    assert models[0].context_window == 1048576

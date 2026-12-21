import json

import httpx
import pytest
import respx

from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.openai import OpenAIProvider
from app.providers.schemas import FinishReason
from tests.unit.providers.conftest import OPENAI_URL
from tests.unit.providers.helpers import collect, request, sse, sse_response

COMPLETION = {
    "id": "chatcmpl-123",
    "object": "chat.completion",
    "model": "gpt-4o-mini-2024-07-18",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}
    ],
    "usage": {
        "prompt_tokens": 20,
        "completion_tokens": 5,
        "total_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 8},
        "completion_tokens_details": {"reasoning_tokens": 2},
    },
}


async def test_complete_translates_request_and_response(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(f"{OPENAI_URL}/chat/completions").respond(json=COMPLETION)
    resp = await openai.complete(
        request(
            temperature=0.2,
            max_tokens=50,
            stop=["END"],
            seed=7,
            user="u1",
            response_format={"type": "json_object"},
        )
    )
    sent = json.loads(route.calls.last.request.content)
    assert route.calls.last.request.headers["authorization"].startswith("Bearer sk-test")
    assert sent == {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hi"},
        ],
        "temperature": 0.2,
        "max_completion_tokens": 50,
        "stop": ["END"],
        "seed": 7,
        "user": "u1",
        "response_format": {"type": "json_object"},
    }
    assert resp.content == "Hello!"
    assert resp.finish_reason is FinishReason.STOP
    assert resp.model == "gpt-4o-mini-2024-07-18"
    assert resp.usage is not None
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (20, 5)
    assert resp.usage.cached_input_tokens == 8
    assert resp.usage.reasoning_tokens == 2
    assert resp.usage.source == "provider"


async def test_json_schema_and_images_are_passed_through(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(f"{OPENAI_URL}/chat/completions").respond(json=COMPLETION)
    await openai.complete(
        request(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What is this?"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://x.test/a.png", "detail": "low"},
                        },
                    ],
                }
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "out", "schema": {"type": "object"}, "strict": True},
            },
        )
    )
    sent = json.loads(route.calls.last.request.content)
    assert sent["messages"][0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "https://x.test/a.png", "detail": "low"},
    }
    assert sent["response_format"]["json_schema"] == {
        "name": "out",
        "schema": {"type": "object"},
        "strict": True,
    }


async def test_compatible_server_can_use_legacy_max_tokens(mock_http: respx.MockRouter) -> None:
    from app.providers.base import ProviderConfig
    from app.providers.openai import OpenAICompatibleProvider

    route = mock_http.post("http://vllm.test/v1/chat/completions").respond(json=COMPLETION)
    provider = OpenAICompatibleProvider(
        ProviderConfig(name="vllm", options={"max_tokens_field": "max_tokens"}),
        httpx.AsyncClient(base_url="http://vllm.test/v1"),
    )
    await provider.complete(request(max_tokens=10))
    assert json.loads(route.calls.last.request.content)["max_tokens"] == 10
    await provider.aclose()


async def test_refusal_maps_to_content_filter(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    body = {
        **COMPLETION,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": None, "refusal": "I can't help."},
                "finish_reason": "stop",
            }
        ],
    }
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(json=body)
    resp = await openai.complete(request())
    assert resp.finish_reason is FinishReason.CONTENT_FILTER
    assert resp.content == "I can't help."


async def test_missing_usage_is_none(openai: OpenAIProvider, mock_http: respx.MockRouter) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(
        json={k: v for k, v in COMPLETION.items() if k != "usage"}
    )
    assert (await openai.complete(request())).usage is None


async def test_stream_yields_deltas_usage_and_finish(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    chunks = [
        {
            "id": "c1",
            "model": "m",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}],
        },
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"content": "Hel"}}]},
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"content": "lo"}}]},
        {
            "id": "c1",
            "model": "m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
        },
        {
            "id": "c1",
            "model": "m",
            "choices": [],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        },
        "[DONE]",
    ]
    route = mock_http.post(f"{OPENAI_URL}/chat/completions").mock(
        return_value=sse_response(sse(*chunks))
    )
    acc = await collect(openai, request())
    sent = json.loads(route.calls.last.request.content)
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}
    assert acc.text == "Hello"
    assert acc.finish_reason is FinishReason.LENGTH
    assert acc.usage is not None
    assert acc.usage.output_tokens == 2
    assert acc.response_id == "c1"


async def test_stream_cut_off_before_finish_raises(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    chunks = [{"id": "c1", "choices": [{"index": 0, "delta": {"content": "Hel"}}]}]
    mock_http.post(f"{OPENAI_URL}/chat/completions").mock(return_value=sse_response(sse(*chunks)))
    with pytest.raises(ProviderError) as exc:
        await collect(openai, request())
    assert exc.value.kind is ProviderErrorKind.CONNECTION
    assert exc.value.possibly_billed


async def test_stream_error_chunk_raises(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    chunks = [{"error": {"message": "The server had an error", "type": "server_error"}}]
    mock_http.post(f"{OPENAI_URL}/chat/completions").mock(return_value=sse_response(sse(*chunks)))
    with pytest.raises(ProviderError) as exc:
        await collect(openai, request())
    assert exc.value.kind is ProviderErrorKind.SERVER_ERROR


async def test_stream_http_error_raised_before_any_event(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(
        429,
        json={
            "error": {
                "message": "Rate limit reached",
                "type": "requests",
                "code": "rate_limit_exceeded",
            }
        },
        headers={"retry-after": "3"},
    )
    with pytest.raises(ProviderError) as exc:
        await collect(openai, request())
    assert exc.value.kind is ProviderErrorKind.RATE_LIMITED
    assert exc.value.retry_after_s == 3.0


@pytest.mark.parametrize(
    ("status", "error", "kind"),
    [
        (
            400,
            {
                "message": "too long",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            },
            ProviderErrorKind.CONTEXT_LENGTH,
        ),
        (
            400,
            {"message": "bad", "type": "invalid_request_error", "code": "content_policy_violation"},
            ProviderErrorKind.CONTENT_FILTER,
        ),
        (
            400,
            {"message": "bad param", "type": "invalid_request_error", "param": "temperature"},
            ProviderErrorKind.INVALID_REQUEST,
        ),
        (
            401,
            {
                "message": "Incorrect API key provided: sk-abc...",
                "type": "invalid_request_error",
                "code": "invalid_api_key",
            },
            ProviderErrorKind.AUTHENTICATION,
        ),
        (
            404,
            {
                "message": "The model does not exist",
                "type": "invalid_request_error",
                "code": "model_not_found",
            },
            ProviderErrorKind.NOT_FOUND,
        ),
        (
            429,
            {
                "message": "You exceeded your current quota",
                "type": "insufficient_quota",
                "code": "insufficient_quota",
            },
            ProviderErrorKind.QUOTA_EXCEEDED,
        ),
        (500, {"message": "server error", "type": "server_error"}, ProviderErrorKind.SERVER_ERROR),
        (503, {"message": "overloaded", "type": "server_error"}, ProviderErrorKind.OVERLOADED),
    ],
)
async def test_error_normalization(
    openai: OpenAIProvider,
    mock_http: respx.MockRouter,
    status: int,
    error: dict[str, str],
    kind: ProviderErrorKind,
) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(status, json={"error": error})
    with pytest.raises(ProviderError) as exc:
        await openai.complete(request())
    assert exc.value.kind is kind
    assert exc.value.status_code == status
    assert exc.value.provider == "openai"


async def test_non_json_error_body_still_classified(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(502, text="<html>Bad gateway</html>")
    with pytest.raises(ProviderError) as exc:
        await openai.complete(request())
    assert exc.value.kind is ProviderErrorKind.SERVER_ERROR


@pytest.mark.parametrize("body", [b"not json", b"[1,2]", b'{"choices": []}', b'{"id": "x"}'])
async def test_invalid_success_body_is_invalid_response(
    openai: OpenAIProvider, mock_http: respx.MockRouter, body: bytes
) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(200, content=body)
    with pytest.raises(ProviderError) as exc:
        await openai.complete(request())
    assert exc.value.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_timeout_is_normalized(openai: OpenAIProvider, mock_http: respx.MockRouter) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderError) as exc:
        await openai.complete(request())
    assert exc.value.kind is ProviderErrorKind.TIMEOUT
    assert exc.value.possibly_billed


async def test_redirects_are_not_followed(
    openai: OpenAIProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(f"{OPENAI_URL}/chat/completions").respond(
        307, headers={"location": "http://169.254.169.254/latest/meta-data"}
    )
    meta = mock_http.post("http://169.254.169.254/latest/meta-data")
    with pytest.raises(ProviderError) as exc:
        await openai.complete(request())
    assert exc.value.kind is ProviderErrorKind.INVALID_RESPONSE
    assert not meta.called


async def test_list_models(openai: OpenAIProvider, mock_http: respx.MockRouter) -> None:
    mock_http.get(f"{OPENAI_URL}/models").respond(
        json={
            "object": "list",
            "data": [{"id": "gpt-4o-mini", "object": "model", "owned_by": "openai"}],
        }
    )
    models = await openai.list_models()
    assert [(m.id, m.provider) for m in models] == [("gpt-4o-mini", "openai")]

import json
from typing import Any

import pytest
import respx

from app.providers.anthropic import AnthropicProvider
from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.schemas import FinishReason
from tests.unit.providers.conftest import ANTHROPIC_URL
from tests.unit.providers.helpers import collect, request, sse, sse_response

MESSAGE = {
    "id": "msg_01",
    "type": "message",
    "role": "assistant",
    "model": "claude-test",
    "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": " there"}],
    "stop_reason": "end_turn",
    "usage": {
        "input_tokens": 10,
        "output_tokens": 4,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 20,
    },
}


async def test_complete_translates_request_and_usage(
    anthropic: AnthropicProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(f"{ANTHROPIC_URL}/v1/messages").respond(json=MESSAGE)
    resp = await anthropic.complete(
        request(
            messages=[
                {"role": "system", "content": "Be brief."},
                {"role": "developer", "content": "Use English."},
                {"role": "user", "content": "Hi"},
                {"role": "user", "content": "Again"},
                {"role": "assistant", "content": "Yes?"},
                {"role": "user", "content": "Bye"},
            ],
            temperature=0.5,
            stop=["X"],
            user="u1",
        )
    )
    req = route.calls.last.request
    assert req.headers["x-api-key"] == "sk-ant-test"
    assert req.headers["anthropic-version"] == "2023-06-01"
    sent = json.loads(req.content)
    assert sent["system"] == "Be brief.\n\nUse English."
    assert sent["max_tokens"] == 1024  # default applied because Anthropic requires it
    assert sent["stop_sequences"] == ["X"]
    assert sent["metadata"] == {"user_id": "u1"}
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    assert sent["messages"][0]["content"] == [
        {"type": "text", "text": "Hi"},
        {"type": "text", "text": "Again"},
    ]
    assert resp.content == "Hello there"
    assert resp.finish_reason is FinishReason.STOP
    assert resp.usage is not None
    # Total input = uncached + cache reads + cache writes.
    assert resp.usage.input_tokens == 130
    assert resp.usage.cached_input_tokens == 100
    assert resp.usage.cache_write_tokens == 20
    assert resp.usage.output_tokens == 4


async def test_images_and_json_mode(
    anthropic: AnthropicProvider, mock_http: respx.MockRouter
) -> None:
    route = mock_http.post(f"{ANTHROPIC_URL}/v1/messages").respond(json=MESSAGE)
    await anthropic.complete(
        request(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                        {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
                        {"type": "text", "text": "Describe"},
                    ],
                }
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "o", "schema": {"type": "object"}},
            },
        )
    )
    sent = json.loads(route.calls.last.request.content)
    blocks = sent["messages"][0]["content"]
    assert blocks[0]["source"] == {"type": "base64", "media_type": "image/png", "data": "AAAA"}
    assert blocks[1]["source"] == {"type": "url", "url": "https://x.test/a.png"}
    assert "valid JSON" in sent["system"]
    assert '{"type":"object"}' in sent["system"]


async def test_insecure_image_url_rejected_locally(anthropic: AnthropicProvider) -> None:
    with pytest.raises(ProviderError) as exc:
        await anthropic.complete(
            request(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "http://x.test/a.png"}}
                        ],
                    }
                ]
            )
        )
    assert exc.value.kind is ProviderErrorKind.INVALID_REQUEST


async def test_system_only_request_rejected(anthropic: AnthropicProvider) -> None:
    with pytest.raises(ProviderError) as exc:
        await anthropic.complete(request(messages=[{"role": "system", "content": "x"}]))
    assert exc.value.kind is ProviderErrorKind.INVALID_REQUEST


@pytest.mark.parametrize(
    ("stop", "finish"),
    [
        ("max_tokens", FinishReason.LENGTH),
        ("stop_sequence", FinishReason.STOP),
        ("refusal", FinishReason.CONTENT_FILTER),
        ("tool_use", FinishReason.TOOL_CALLS),
        ("pause_turn", FinishReason.OTHER),
    ],
)
async def test_stop_reasons(
    anthropic: AnthropicProvider, mock_http: respx.MockRouter, stop: str, finish: FinishReason
) -> None:
    mock_http.post(f"{ANTHROPIC_URL}/v1/messages").respond(json={**MESSAGE, "stop_reason": stop})
    assert (await anthropic.complete(request())).finish_reason is finish


STREAM: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {
            "id": "msg_01",
            "model": "claude-test",
            "usage": {"input_tokens": 25, "output_tokens": 1, "cache_read_input_tokens": 5},
        },
    },
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "ping"},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lo"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 15}},
    {"type": "message_stop"},
]
NAMES = [e["type"] for e in STREAM]


async def test_stream(anthropic: AnthropicProvider, mock_http: respx.MockRouter) -> None:
    route = mock_http.post(f"{ANTHROPIC_URL}/v1/messages").mock(
        return_value=sse_response(sse(*STREAM, event_names=NAMES))
    )
    acc = await collect(anthropic, request())
    assert json.loads(route.calls.last.request.content)["stream"] is True
    assert acc.text == "Hello"
    assert acc.finish_reason is FinishReason.STOP
    assert acc.response_id == "msg_01"
    assert acc.usage is not None
    assert acc.usage.input_tokens == 30
    assert acc.usage.cached_input_tokens == 5
    assert acc.usage.output_tokens == 15  # cumulative count from message_delta


async def test_stream_overloaded_error_event(
    anthropic: AnthropicProvider, mock_http: respx.MockRouter
) -> None:
    events = [
        STREAM[0],
        STREAM[3],
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    ]
    mock_http.post(f"{ANTHROPIC_URL}/v1/messages").mock(
        return_value=sse_response(
            sse(*events, event_names=["message_start", "content_block_delta", "error"])
        )
    )
    seen: list[str] = []
    with pytest.raises(ProviderError) as exc:
        async for event in anthropic.stream(request()):
            seen.append(event.type)
    assert seen == ["delta"]
    assert exc.value.kind is ProviderErrorKind.OVERLOADED
    assert exc.value.retryable


async def test_stream_without_message_stop_raises(
    anthropic: AnthropicProvider, mock_http: respx.MockRouter
) -> None:
    mock_http.post(f"{ANTHROPIC_URL}/v1/messages").mock(
        return_value=sse_response(sse(*STREAM[:5], event_names=NAMES[:5]))
    )
    with pytest.raises(ProviderError) as exc:
        await collect(anthropic, request())
    assert exc.value.kind is ProviderErrorKind.CONNECTION


@pytest.mark.parametrize(
    ("status", "etype", "message", "kind"),
    [
        (
            400,
            "invalid_request_error",
            "prompt is too long: 250000 tokens > 200000 maximum",
            ProviderErrorKind.CONTEXT_LENGTH,
        ),
        (
            400,
            "invalid_request_error",
            "temperature: range is 0..1",
            ProviderErrorKind.INVALID_REQUEST,
        ),
        (401, "authentication_error", "invalid x-api-key", ProviderErrorKind.AUTHENTICATION),
        (403, "permission_error", "no access", ProviderErrorKind.AUTHENTICATION),
        (404, "not_found_error", "model: claude-x", ProviderErrorKind.NOT_FOUND),
        (413, "request_too_large", "too large", ProviderErrorKind.INVALID_REQUEST),
        (429, "rate_limit_error", "slow down", ProviderErrorKind.RATE_LIMITED),
        (500, "api_error", "oops", ProviderErrorKind.SERVER_ERROR),
        (529, "overloaded_error", "Overloaded", ProviderErrorKind.OVERLOADED),
        (503, "overloaded_error", "Overloaded", ProviderErrorKind.OVERLOADED),
    ],
)
async def test_error_normalization(
    anthropic: AnthropicProvider,
    mock_http: respx.MockRouter,
    status: int,
    etype: str,
    message: str,
    kind: ProviderErrorKind,
) -> None:
    mock_http.post(f"{ANTHROPIC_URL}/v1/messages").respond(
        status,
        json={"type": "error", "error": {"type": etype, "message": message}},
        headers={"retry-after": "2"},
    )
    with pytest.raises(ProviderError) as exc:
        await anthropic.complete(request())
    assert exc.value.kind is kind
    assert exc.value.provider_code == etype
    assert exc.value.retry_after_s == 2.0


async def test_list_models(anthropic: AnthropicProvider, mock_http: respx.MockRouter) -> None:
    mock_http.get(f"{ANTHROPIC_URL}/v1/models").respond(
        json={
            "data": [{"id": "claude-x", "display_name": "Claude X", "type": "model"}],
            "has_more": False,
        }
    )
    models = await anthropic.list_models()
    assert [(m.id, m.display_name) for m in models] == [("claude-x", "Claude X")]

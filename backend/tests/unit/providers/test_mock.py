import random
import time

import pytest

from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.http import ProviderTimeout
from app.providers.mock import MockBehavior, MockProvider
from app.providers.schemas import FinishReason, StreamDelta
from tests.unit.providers.helpers import collect, request


@pytest.fixture
def mock() -> MockProvider:
    return MockProvider(rng=random.Random(42))


async def test_echo(mock: MockProvider) -> None:
    resp = await mock.complete(request(model="echo"))
    assert resp.content == "Echo: Hi"
    assert resp.finish_reason is FinishReason.STOP
    assert resp.usage is not None
    assert resp.usage.output_tokens == 2
    assert resp.usage.input_tokens > 0


async def test_json_model(mock: MockProvider) -> None:
    resp = await mock.complete(request(model="json"))
    assert resp.content == '{"echo": "Hi"}'


async def test_max_tokens_truncates_with_length(mock: MockProvider) -> None:
    resp = await mock.complete(request(model="lorem", max_tokens=5))
    assert len(resp.content.split()) == 5
    assert resp.usage is not None
    assert resp.usage.output_tokens == 5
    resp = await mock.complete(
        request(model="echo", max_tokens=1, messages=[{"role": "user", "content": "a b c"}])
    )
    assert resp.finish_reason is FinishReason.LENGTH


async def test_stream_matches_complete(mock: MockProvider) -> None:
    req = request(model="lorem", max_tokens=8)
    acc = await collect(mock, req)
    full = await mock.complete(req)
    assert acc.text == full.content
    assert acc.usage == full.usage
    assert acc.finish_reason is FinishReason.STOP


@pytest.mark.parametrize(
    ("modifier", "kind"),
    [
        ("error-429", ProviderErrorKind.RATE_LIMITED),
        ("error-500", ProviderErrorKind.SERVER_ERROR),
        ("error-503", ProviderErrorKind.OVERLOADED),
        ("error-401", ProviderErrorKind.AUTHENTICATION),
        ("error-quota", ProviderErrorKind.QUOTA_EXCEEDED),
        ("error-context", ProviderErrorKind.CONTEXT_LENGTH),
        ("error-content-filter", ProviderErrorKind.CONTENT_FILTER),
        ("invalid-response", ProviderErrorKind.INVALID_RESPONSE),
    ],
)
async def test_injected_errors(mock: MockProvider, modifier: str, kind: ProviderErrorKind) -> None:
    with pytest.raises(ProviderError) as exc:
        await mock.complete(request(model=f"echo+{modifier}"))
    assert exc.value.kind is kind
    with pytest.raises(ProviderError):
        await collect(mock, request(model=f"echo+{modifier}"))


async def test_rate_limit_carries_retry_after(mock: MockProvider) -> None:
    with pytest.raises(ProviderError) as exc:
        await mock.complete(request(model="echo+error-429"))
    assert exc.value.retry_after_s == 1.0


async def test_fail_rate_is_statistical(mock: MockProvider) -> None:
    failures = 0
    for _ in range(400):
        try:
            await mock.complete(request(model="echo+fail-rate-0.25"))
        except ProviderError:
            failures += 1
    assert 60 <= failures <= 140  # ~100 expected; seeded RNG keeps this deterministic


async def test_latency(mock: MockProvider) -> None:
    start = time.perf_counter()
    await mock.complete(request(model="echo+latency-50ms"))
    assert time.perf_counter() - start >= 0.045


async def test_timeout_respects_read_timeout(mock: MockProvider) -> None:
    start = time.perf_counter()
    with pytest.raises(ProviderError) as exc:
        await mock.complete(request(model="echo+timeout"), timeout=ProviderTimeout(read=0.05))
    assert exc.value.kind is ProviderErrorKind.TIMEOUT
    assert time.perf_counter() - start < 1


async def test_stream_abort_after_tokens(mock: MockProvider) -> None:
    seen = []
    with pytest.raises(ProviderError) as exc:
        async for event in mock.stream(request(model="lorem+abort-after-3")):
            seen.append(event)
    assert len([e for e in seen if isinstance(e, StreamDelta)]) == 3
    assert exc.value.kind is ProviderErrorKind.CONNECTION


async def test_no_usage(mock: MockProvider) -> None:
    assert (await mock.complete(request(model="echo+no-usage"))).usage is None


@pytest.mark.parametrize("model", ["nope", "echo+latency-fast", "echo+error-999", "echo+wat"])
def test_bad_model_ids(model: str) -> None:
    with pytest.raises(ProviderError):
        MockBehavior.parse(model)


def test_modifiers_combine() -> None:
    b = MockBehavior.parse("mock/echo+latency-10ms+tpt-5ms+fail-rate-0.5+no-usage")
    assert (b.base, b.latency_s, b.per_token_s, b.fail_rate, b.no_usage) == (
        "echo",
        0.01,
        0.005,
        0.5,
        True,
    )


async def test_list_models(mock: MockProvider) -> None:
    assert [m.id for m in await mock.list_models()] == ["echo", "lorem", "json", "judge"]

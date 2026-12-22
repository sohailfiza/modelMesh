import uuid
from decimal import Decimal

from app.billing.pricing import Price, compute_cost, estimate_max_cost
from app.billing.tokens import estimate_input_tokens, estimate_text_tokens
from app.providers.schemas import ChatRequest

PRICE = Price(
    pricing_id=uuid.uuid4(),
    version=1,
    input_per_mtok=Decimal("3"),
    output_per_mtok=Decimal("15"),
    cached_input_per_mtok=Decimal("0.3"),
    cache_write_per_mtok=Decimal("3.75"),
)


def test_cost_without_caching() -> None:
    cost = compute_cost(PRICE, input_tokens=1_000_000, output_tokens=100_000)
    assert cost == Decimal("3") + Decimal("1.5")


def test_cached_and_cache_write_tokens_are_not_double_counted() -> None:
    # 1000 total input = 600 uncached + 300 cache reads + 100 cache writes
    cost = compute_cost(
        PRICE,
        input_tokens=1000,
        output_tokens=0,
        cached_input_tokens=300,
        cache_write_tokens=100,
    )
    expected = (600 * Decimal("3") + 300 * Decimal("0.3") + 100 * Decimal("3.75")) / 1_000_000
    assert cost == expected


def test_inconsistent_usage_never_goes_negative() -> None:
    assert compute_cost(PRICE, input_tokens=10, output_tokens=0, cached_input_tokens=50) >= 0


def test_estimate_is_upper_bound() -> None:
    est = estimate_max_cost(PRICE, input_tokens=1000, max_output_tokens=500)
    actual = compute_cost(PRICE, input_tokens=1000, output_tokens=200, cached_input_tokens=500)
    assert est >= actual


def test_token_estimates() -> None:
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("abcd") == 1
    assert estimate_text_tokens("abcde") == 2
    req = ChatRequest.model_validate(
        {"model": "m", "messages": [{"role": "user", "content": "x" * 40}]}
    )
    assert estimate_input_tokens(req) == 3 + 4 + 10
    with_image = ChatRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
                    ],
                }
            ],
        }
    )
    assert estimate_input_tokens(with_image) == 3 + 4 + 1 + 1000

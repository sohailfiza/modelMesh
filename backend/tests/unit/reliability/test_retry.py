import random

from app.reliability.retry import RetryPolicy


def test_backoff_is_capped_exponential_with_full_jitter() -> None:
    policy = RetryPolicy(base_delay_s=0.5, max_delay_s=2.0)
    rng = random.Random(0)
    for attempt, cap in [(1, 0.5), (2, 1.0), (3, 2.0), (6, 2.0)]:
        delays = [policy.delay(attempt, None, rng) for _ in range(200)]
        assert all(d is not None and 0 <= d <= cap for d in delays)
        assert max(d for d in delays if d is not None) > cap * 0.8  # jitter spans the range


def test_retry_after_is_honored_as_minimum() -> None:
    policy = RetryPolicy(base_delay_s=0.1, max_delay_s=0.2, max_retry_after_s=10)
    assert policy.delay(1, 3.0, random.Random(0)) == 3.0


def test_retry_after_longer_than_cap_stops_retrying() -> None:
    assert RetryPolicy(max_retry_after_s=5).delay(1, 30.0, random.Random(0)) is None


def test_policy_overrides_cannot_exceed_server_caps() -> None:
    base = RetryPolicy(max_total_attempts=4)
    tuned = base.with_overrides({"max_total_attempts": 50, "max_attempts_per_candidate": 9})
    assert tuned.max_total_attempts == 4
    assert tuned.max_attempts_per_candidate == 5
    assert base.with_overrides({}) == base

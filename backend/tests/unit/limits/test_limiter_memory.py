"""The per-process limiter (also the Redis-outage fallback) implements the same algorithm as the
Lua script; tests/integration/test_rate_limits.py runs the same scenarios against Redis."""

from __future__ import annotations

import uuid

import pytest

from app.rate_limiting.limiter import (
    OVERSIZE,
    WINDOW_MS,
    MemoryLimitBackend,
    ScopeLimits,
    build_checks,
    scope_key,
)

T0 = 1_766_000_000_000 - (1_766_000_000_000 % WINDOW_MS)  # a minute boundary (ms)


class Clock:
    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __call__(self) -> float:
        return self.ms / 1000


def scope(**limits: int) -> list[ScopeLimits]:
    return [ScopeLimits("project", "p:1", **limits)]


async def admit(
    b: MemoryLimitBackend, scopes: list[ScopeLimits], now_ms: int, tokens: int = 0, m: str = "r"
) -> tuple[int, int]:
    return await b.admit(build_checks(scopes, now_ms, None), m, tokens, now_ms, 600_000)


async def test_rpm_counts_requests_and_reports_retry_after() -> None:
    clock = Clock(T0)
    b = MemoryLimitBackend(clock)
    for i in range(3):
        assert await admit(b, scope(rpm=3), T0 + i) == (-1, 0)
    index, retry = await admit(b, scope(rpm=3), T0 + 10_000)
    assert index == 0
    assert retry == WINDOW_MS - 10_000  # until the current bucket rolls over


async def test_sliding_window_weights_previous_bucket() -> None:
    clock = Clock(T0)
    b = MemoryLimitBackend(clock)
    for _ in range(10):
        assert (await admit(b, scope(rpm=10), T0))[0] == -1
    # 30 s into the next minute, half of the previous bucket still counts: 10 * 0.5 = 5.
    later = T0 + WINDOW_MS + WINDOW_MS // 2
    clock.ms = later
    admitted = 0
    while (await admit(b, scope(rpm=10), later))[0] == -1:
        admitted += 1
    assert admitted == 5


async def test_tpm_precharge_and_oversize() -> None:
    b = MemoryLimitBackend(Clock(T0))
    assert await admit(b, scope(tpm=1000), T0, tokens=600) == (-1, 0)
    assert (await admit(b, scope(tpm=1000), T0, tokens=600))[0] == 0
    assert await admit(b, scope(tpm=1000), T0, tokens=5000) == (0, OVERSIZE)


async def test_settle_corrects_token_counters() -> None:
    clock = Clock(T0)
    b = MemoryLimitBackend(clock)
    checks = build_checks(scope(tpm=1000), T0, None)
    assert await b.admit(checks, "a", 900, T0, 600_000) == (-1, 0)
    await b.settle(checks, "a", 100 - 900)  # actual usage was 100 tokens
    assert (await admit(b, scope(tpm=1000), T0, tokens=800))[0] == -1


async def test_concurrency_lease_and_release() -> None:
    b = MemoryLimitBackend(Clock(T0))
    s = scope(max_concurrent=2)
    checks = build_checks(s, T0, None)
    assert await b.admit(checks, "a", 0, T0, 600_000) == (-1, 0)
    assert await b.admit(checks, "b", 0, T0, 600_000) == (-1, 0)
    assert (await b.admit(checks, "c", 0, T0, 600_000))[0] == 0
    await b.settle(checks, "a", 0)
    assert await b.admit(checks, "c", 0, T0, 600_000) == (-1, 0)


async def test_expired_leases_are_dropped() -> None:
    b = MemoryLimitBackend(Clock(T0))
    checks = build_checks(scope(max_concurrent=1), T0, None)
    assert await b.admit(checks, "a", 0, T0, 1000) == (-1, 0)
    assert (await b.admit(checks, "b", 0, T0 + 500, 1000))[0] == 0
    assert await b.admit(checks, "b", 0, T0 + 1500, 1000) == (-1, 0)  # a's lease expired


async def test_daily_limit_retry_after_is_time_to_midnight() -> None:
    b = MemoryLimitBackend(Clock(T0))
    assert (await admit(b, scope(daily_tokens=100), T0, tokens=100))[0] == -1
    index, retry = await admit(b, scope(daily_tokens=100), T0, tokens=1)
    assert index == 0
    assert 0 < retry <= 86_400_000


async def test_failure_in_one_scope_increments_nothing() -> None:
    clock = Clock(T0)
    b = MemoryLimitBackend(clock)
    scopes = [
        ScopeLimits("organization", "o:1", rpm=100),
        ScopeLimits("project", "p:1", rpm=1),
    ]
    assert (await admit(b, scopes, T0))[0] == -1
    assert (await admit(b, scopes, T0))[0] == 1  # project blocks
    # The org counter saw exactly one request: 99 more fit when the project limit is lifted.
    org_only = [ScopeLimits("organization", "o:1", rpm=100)]
    admitted = 0
    while (await admit(b, org_only, T0))[0] == -1:
        admitted += 1
    assert admitted == 99


def test_scope_keys_are_stable_and_hash_end_users() -> None:
    org = uuid.uuid4()
    assert scope_key("global", None) == "g"
    assert scope_key("project", org) == f"p:{org}"
    key = scope_key("end_user", None, org=org, end_user="alice@example.com")
    assert "alice" not in key  # raw end-user identifiers never land in Redis keys
    assert key == scope_key("end_user", None, org=org, end_user="alice@example.com")


@pytest.mark.parametrize("kind", ["rpm", "tpm", "max_concurrent", "daily_tokens", "monthly_tokens"])
def test_each_limit_kind_builds_a_check(kind: str) -> None:
    checks = build_checks(scope(**{kind: 5}), T0, None)
    assert len(checks) == 1
    assert checks[0].limit == 5

import pytest

from app.core.redis import RedisClient
from app.routing.stats import ModelStatsStore
from tests.conftest import make_settings


async def test_records_latency_percentiles_and_success_rate(redis: RedisClient) -> None:
    store = ModelStatsStore(redis, cache_ttl_s=0)
    for ms in range(1, 101):
        await store.record("p/m", ok=True, latency_ms=float(ms))
    for _ in range(25):
        await store.record("p/m", ok=False, latency_ms=None)
    stats = await store.get_many(["p/m", "p/other"])
    st = stats["p/m"]
    assert st.samples == 100
    assert st.p50_ms == pytest.approx(50.5, abs=1)
    assert st.p95_ms == pytest.approx(95, abs=1.5)
    assert st.calls == 125
    assert st.success_rate == pytest.approx(100 / 125)
    assert stats["p/other"].samples == 0
    assert stats["p/other"].success_rate is None


async def test_latency_window_is_bounded(redis: RedisClient) -> None:
    store = ModelStatsStore(redis, cache_ttl_s=0)
    for ms in range(500):
        await store.record("p/m", ok=True, latency_ms=float(ms))
    assert (await store.get_many(["p/m"]))["p/m"].samples == 200


async def test_reads_are_cached(redis: RedisClient) -> None:
    store = ModelStatsStore(redis, cache_ttl_s=60)
    await store.record("p/m", ok=True, latency_ms=10)
    first = (await store.get_many(["p/m"]))["p/m"]
    await store.record("p/m", ok=True, latency_ms=10)
    assert (await store.get_many(["p/m"]))["p/m"] == first
    store.clear_cache()
    assert (await store.get_many(["p/m"]))["p/m"].samples == 2


async def test_redis_outage_reports_unknown_stats() -> None:
    dead = RedisClient(make_settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_s=0.2))
    try:
        store = ModelStatsStore(dead)
        await store.record("p/m", ok=True, latency_ms=5)  # swallowed, counted
        assert (await store.get_many(["p/m"]))["p/m"].samples == 0
    finally:
        await dead.close()

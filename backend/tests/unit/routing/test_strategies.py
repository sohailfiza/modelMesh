import uuid

from app.routing.stats import ModelStats
from app.routing.strategies import STRATEGIES
from app.routing.types import Candidate
from tests.unit.routing.helpers import model, rreq


def cands(*specs: tuple[str, int, int]) -> list[Candidate]:
    return [Candidate(model(ref), priority=p, weight=w) for ref, p, w in specs]


def refs(cs: list[Candidate]) -> list[str]:
    return [c.model.ref for c in cs]


def test_priority_orders_by_priority_then_name() -> None:
    ranked = STRATEGIES["priority"].rank(
        cands(("a/x", 1, 1), ("b/y", 5, 1), ("a/w", 1, 1)), rreq(), {}
    )
    assert refs(ranked) == ["b/y", "a/w", "a/x"]


def test_lowest_cost_ranks_unpriced_last() -> None:
    cheap, pricey, unpriced = model("a/cheap"), model("a/pricey"), model("a/none", price=None)
    from decimal import Decimal

    cs = [
        Candidate(pricey, est_cost_usd=Decimal("0.5")),
        Candidate(unpriced, est_cost_usd=None),
        Candidate(cheap, est_cost_usd=Decimal("0.1")),
    ]
    ranked = STRATEGIES["lowest_cost"].rank(cs, rreq(), {})
    assert refs(ranked) == ["a/cheap", "a/pricey", "a/none"]
    assert ranked[0].score_inputs["est_cost_usd"] == "0.1"


def test_lowest_latency_needs_enough_samples() -> None:
    stats = {
        "a/fast": ModelStats(samples=50, p50_ms=100, p95_ms=200),
        "a/slow": ModelStats(samples=50, p50_ms=900, p95_ms=1500),
        "a/new": ModelStats(samples=2, p50_ms=10, p95_ms=10),  # too few samples to trust
    }
    ranked = STRATEGIES["lowest_latency"].rank(
        cands(("a/slow", 0, 1), ("a/new", 9, 1), ("a/fast", 0, 1)), rreq(), stats
    )
    assert refs(ranked) == ["a/fast", "a/slow", "a/new"]


def test_availability_prefers_healthy_and_treats_unknown_as_healthy() -> None:
    stats = {
        "a/flaky": ModelStats(calls=100, errors=40),
        "a/solid": ModelStats(calls=100, errors=1),
    }
    ranked = STRATEGIES["availability"].rank(
        cands(("a/flaky", 9, 1), ("a/solid", 0, 1), ("a/unknown", 0, 1)), rreq(), stats
    )
    assert refs(ranked) == ["a/unknown", "a/solid", "a/flaky"]
    assert ranked[0].score_inputs["success_rate"] is None


def test_weighted_is_deterministic_per_seed_and_respects_weights() -> None:
    strategy = STRATEGIES["weighted"]
    picks: dict[str, int] = {"a/x": 0, "a/y": 0}
    for i in range(4000):
        ranked = strategy.rank(cands(("a/x", 0, 3), ("a/y", 0, 1)), rreq(seed=uuid.UUID(int=i)), {})
        picks[ranked[0].model.ref] += 1
        assert len(ranked) == 2
    share = picks["a/x"] / 4000
    assert 0.70 < share < 0.80  # 3:1 weights
    seed = uuid.UUID(int=12345)
    first = strategy.rank(cands(("a/x", 0, 3), ("a/y", 0, 1)), rreq(seed=seed), {})
    again = strategy.rank(cands(("a/x", 0, 3), ("a/y", 0, 1)), rreq(seed=seed), {})
    assert refs(first) == refs(again)


def test_weighted_zero_weight_is_never_primary() -> None:
    for i in range(200):
        ranked = STRATEGIES["weighted"].rank(
            cands(("a/x", 0, 1), ("a/never", 0, 0)), rreq(seed=uuid.UUID(int=i)), {}
        )
        assert ranked[0].model.ref == "a/x"


def test_all_documented_strategies_are_registered() -> None:
    assert set(STRATEGIES) == {
        "explicit",
        "priority",
        "lowest_cost",
        "lowest_latency",
        "availability",
        "capability",
        "weighted",
    }

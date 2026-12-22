"""Pluggable ranking strategies (LLD §4.3).

A strategy orders the candidates that survived the hard filters. It never removes candidates;
filtering is the router's job. Each strategy records the inputs it used in
``Candidate.score_inputs`` so the decision can be explained.

To add a strategy: subclass ``RoutingStrategy``, set ``name``, and add it to ``STRATEGIES``.
A quality-based strategy is deliberately absent: it requires evaluation results (Phase 6).
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import ClassVar

from app.routing.stats import ModelStats
from app.routing.types import Candidate, RoutingRequest


class RoutingStrategy(ABC):
    name: ClassVar[str]

    @abstractmethod
    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]: ...

    @property
    def needs_stats(self) -> bool:
        return False


def _by_priority(c: Candidate) -> tuple[int, str]:
    return (-c.priority, c.model.ref)


class ExplicitStrategy(RoutingStrategy):
    """The requested model first; any fallbacks keep the order the router built."""

    name = "explicit"

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        return list(candidates)


class PriorityStrategy(RoutingStrategy):
    name = "priority"

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        for c in candidates:
            c.score = float(c.priority)
            c.score_inputs = {"priority": c.priority}
        return sorted(candidates, key=_by_priority)


class CapabilityStrategy(PriorityStrategy):
    """Capability matching happens in the filter step; survivors are ordered by priority."""

    name = "capability"

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        ranked = super().rank(candidates, req, stats)
        for c in ranked:
            c.score_inputs["required"] = sorted(req.required_capabilities)
        return ranked


class LowestCostStrategy(RoutingStrategy):
    """Cheapest estimated request cost first. Models without a price are ranked last."""

    name = "lowest_cost"

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        for c in candidates:
            c.score = float(c.est_cost_usd) if c.est_cost_usd is not None else None
            c.score_inputs = {
                "est_cost_usd": str(c.est_cost_usd) if c.est_cost_usd is not None else None,
                "price_version": c.model.price.version if c.model.price else None,
            }
        return sorted(
            candidates,
            key=lambda c: (c.est_cost_usd is None, c.est_cost_usd or 0, *_by_priority(c)),
        )


class LowestLatencyStrategy(RoutingStrategy):
    """Lowest rolling p50 first. Models with fewer than ``min_samples`` are ranked after the
    measured ones, in priority order, so the decision never rests on one or two samples."""

    name = "lowest_latency"
    min_samples: ClassVar[int] = 5

    @property
    def needs_stats(self) -> bool:
        return True

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        def key(c: Candidate) -> tuple[bool, float, int, str]:
            st = stats.get(c.model.ref, ModelStats())
            measured = st.samples >= self.min_samples and st.p50_ms is not None
            c.score = st.p50_ms if measured else None
            c.score_inputs = {"p50_ms": st.p50_ms, "samples": st.samples}
            return (not measured, st.p50_ms if measured and st.p50_ms else 0.0, *_by_priority(c))

        return sorted(candidates, key=key)


class AvailabilityStrategy(RoutingStrategy):
    """Highest recent success rate first (priority breaks ties). Models with fewer than
    ``min_calls`` recent calls are treated as healthy so new models still receive traffic."""

    name = "availability"
    min_calls: ClassVar[int] = 5

    @property
    def needs_stats(self) -> bool:
        return True

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        def key(c: Candidate) -> tuple[float, int, str]:
            st = stats.get(c.model.ref, ModelStats())
            rate = st.success_rate if st.calls >= self.min_calls else None
            effective = 1.0 if rate is None else rate
            c.score = effective
            c.score_inputs = {"success_rate": rate, "calls": st.calls}
            return (-effective, *_by_priority(c))

        return sorted(candidates, key=key)


class WeightedStrategy(RoutingStrategy):
    """Deterministic weighted choice: ``sha256(request_id) mod sum(weights)`` picks the primary,
    so a request's routing can be reproduced from its id. The rest follow by weight."""

    name = "weighted"

    def rank(
        self, candidates: list[Candidate], req: RoutingRequest, stats: Mapping[str, ModelStats]
    ) -> list[Candidate]:
        ordered = sorted(candidates, key=lambda c: (-c.weight, c.model.ref))
        total = sum(max(c.weight, 0) for c in ordered)
        if total <= 0:
            return ordered
        point = int.from_bytes(hashlib.sha256(req.seed.bytes).digest()[:8], "big") % total
        acc = 0
        chosen = ordered[0]
        for c in sorted(ordered, key=lambda c: c.model.ref):  # stable bucket layout
            acc += max(c.weight, 0)
            if point < acc:
                chosen = c
                break
        for c in ordered:
            c.score = c.weight / total
            c.score_inputs = {"weight": c.weight, "share": round(c.weight / total, 4)}
        return [chosen, *[c for c in ordered if c is not chosen]]


STRATEGIES: dict[str, RoutingStrategy] = {
    s.name: s
    for s in (
        ExplicitStrategy(),
        PriorityStrategy(),
        CapabilityStrategy(),
        LowestCostStrategy(),
        LowestLatencyStrategy(),
        AvailabilityStrategy(),
        WeightedStrategy(),
    )
}

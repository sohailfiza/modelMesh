"""Routing inputs, outputs and policy value objects (LLD §4.1)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.catalog.snapshot import ModelEntry


@dataclass(frozen=True, slots=True)
class RoutingConstraints:
    max_cost_usd: Decimal | None = None
    max_latency_ms: int | None = None

    def tightened(self, other: RoutingConstraints) -> RoutingConstraints:
        """Client constraints may only tighten policy constraints, never loosen them."""

        def lower[T: (Decimal, int)](a: T | None, b: T | None) -> T | None:
            if a is None:
                return b
            if b is None:
                return a
            return min(a, b)

        return RoutingConstraints(
            max_cost_usd=lower(self.max_cost_usd, other.max_cost_usd),
            max_latency_ms=lower(self.max_latency_ms, other.max_latency_ms),
        )


@dataclass(frozen=True, slots=True)
class AccessRules:
    """Merged org- and project-level access policy. A model must pass every rule set."""

    rule_sets: tuple[AccessRuleSet, ...] = ()

    def permits(self, model: ModelEntry) -> bool:
        return all(r.permits(model) for r in self.rule_sets)

    @property
    def allow_cross_provider_fallback(self) -> bool:
        return all(r.allow_cross_provider_fallback for r in self.rule_sets)

    @property
    def max_cost_per_request_usd(self) -> Decimal | None:
        caps = [r.max_cost_per_request_usd for r in self.rule_sets if r.max_cost_per_request_usd]
        return min(caps) if caps else None


@dataclass(frozen=True, slots=True)
class AccessRuleSet:
    allowed_providers: frozenset[str] | None = None
    denied_providers: frozenset[str] = frozenset()
    allowed_models: frozenset[str] | None = None
    denied_models: frozenset[str] = frozenset()
    allow_cross_provider_fallback: bool = True
    max_cost_per_request_usd: Decimal | None = None

    def permits(self, model: ModelEntry) -> bool:
        if model.provider in self.denied_providers or model.ref in self.denied_models:
            return False
        if self.allowed_providers is not None and model.provider not in self.allowed_providers:
            return False
        return self.allowed_models is None or model.ref in self.allowed_models


@dataclass(frozen=True, slots=True)
class PolicyCandidate:
    model: str  # "provider/name"
    priority: int = 0
    weight: int = 1
    timeout_s: float | None = None


@dataclass(frozen=True, slots=True)
class FallbackConfig:
    enabled: bool = True
    max_candidates: int = 3


@dataclass(frozen=True, slots=True)
class ResolvedPolicy:
    id: uuid.UUID | None
    name: str
    strategy: str
    candidates: tuple[PolicyCandidate, ...]
    constraints: RoutingConstraints = RoutingConstraints()
    fallback: FallbackConfig = FallbackConfig()
    retry: dict[str, Any] = field(default_factory=dict)
    allow_client_override: bool = False
    scope: str = "platform"  # platform | organization | project | builtin
    version: int = 0  # routing_policies.version; part of the response-cache namespace


@dataclass(frozen=True, slots=True)
class RoutingRequest:
    requested_model: str
    required_capabilities: frozenset[str]
    est_input_tokens: int
    max_output_tokens: int | None  # as requested by the client (None = model default)
    seed: uuid.UUID  # request id; makes weighted choice deterministic and reproducible
    client_strategy: str | None = None
    client_constraints: RoutingConstraints = RoutingConstraints()
    client_fallback: bool | None = None


@dataclass(slots=True)
class Candidate:
    model: ModelEntry
    priority: int = 0
    weight: int = 1
    timeout_s: float | None = None
    max_output_tokens: int = 0
    est_cost_usd: Decimal | None = None
    score: float | None = None
    score_inputs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"model": self.model.ref, "priority": self.priority}
        if self.est_cost_usd is not None:
            out["est_cost_usd"] = str(self.est_cost_usd.quantize(Decimal("1e-10")))
        if self.score is not None:
            out["score"] = self.score
        if self.score_inputs:
            out["score_inputs"] = self.score_inputs
        return out


@dataclass(frozen=True, slots=True)
class Rejection:
    model: str
    reason: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"model": self.model, "reason": self.reason, "detail": self.detail}


@dataclass(slots=True)
class RoutingDecision:
    policy: ResolvedPolicy
    strategy: str
    candidates: list[Candidate]
    rejected: list[Rejection]
    explanation: str

    @property
    def primary(self) -> Candidate:
        return self.candidates[0]

    def to_dict(self, *, verbose: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "policy": self.policy.name,
            "policy_id": str(self.policy.id) if self.policy.id else None,
            "strategy": self.strategy,
            "explanation": self.explanation,
        }
        if verbose:
            out["candidates"] = [c.to_dict() for c in self.candidates]
            out["rejected"] = [r.to_dict() for r in self.rejected]
        return out

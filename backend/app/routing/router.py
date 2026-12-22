"""Deterministic, explainable model routing (LLD §4.2).

resolve policy -> build candidates -> hard filters (each rejection keeps a reason code)
-> rank with the strategy -> apply fallback rules -> truncate -> explain.

No LLM is involved in routing decisions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Protocol

from app.billing.pricing import estimate_max_cost
from app.catalog.snapshot import CatalogSnapshot, ModelEntry
from app.core.errors import InvalidRequestError, PermissionDeniedError, ServiceUnavailableError
from app.routing.stats import ModelStats, ModelStatsStore
from app.routing.strategies import STRATEGIES
from app.routing.types import (
    AccessRules,
    Candidate,
    FallbackConfig,
    PolicyCandidate,
    Rejection,
    ResolvedPolicy,
    RoutingConstraints,
    RoutingDecision,
    RoutingRequest,
)

LATENCY_MIN_SAMPLES = 20
EXPLICIT_PRIMARY_PRIORITY = 1_000_000
# Rejections of an explicitly requested model that are the client's problem, not availability.
_CLIENT_FAULT_REASONS = {
    "capability_missing": "model_capability_missing",
    "context_window": "context_length_exceeded",
    "max_output_tokens": "max_tokens_too_large",
}


class UnknownModelError(InvalidRequestError):
    default_code = "unknown_model"


class ModelNotAllowedError(PermissionDeniedError):
    default_code = "model_not_allowed"


class NoEligibleModelError(ServiceUnavailableError):
    default_code = "no_eligible_model"
    default_message = "No eligible model is available for this request."


class BreakerView(Protocol):
    async def is_open(self, key: str) -> bool: ...


class Router:
    def __init__(
        self,
        *,
        stats: ModelStatsStore,
        breaker: BreakerView,
        provider_configured: Callable[[str], bool],
    ) -> None:
        self._stats = stats
        self._breaker = breaker
        self._configured = provider_configured

    async def route(
        self,
        req: RoutingRequest,
        *,
        catalog: CatalogSnapshot,
        policies: Mapping[str, ResolvedPolicy],
        access: AccessRules,
    ) -> RoutingDecision:
        policy, explicit = self._resolve(req, catalog, policies, access)
        strategy_name = self._strategy_name(req, policy, explicit)
        strategy = STRATEGIES[strategy_name]
        constraints = policy.constraints.tightened(req.client_constraints)
        max_cost = constraints.max_cost_usd
        if access.max_cost_per_request_usd is not None:
            cap = access.max_cost_per_request_usd
            max_cost = cap if max_cost is None else min(max_cost, cap)

        refs = [pc.model for pc in policy.candidates]
        stats: Mapping[str, ModelStats] = {}
        if strategy.needs_stats or constraints.max_latency_ms is not None:
            stats = await self._stats.get_many(refs)

        survivors: list[Candidate] = []
        rejected: list[Rejection] = []
        for pc in policy.candidates:
            model = catalog.get(pc.model)
            if model is None:
                rejected.append(Rejection(pc.model, "unknown_model", "not in the model registry"))
                continue
            reason = await self._reject_reason(model, req, access, max_cost, constraints, stats)
            if reason is not None:
                if explicit is not None and model.id == explicit.id:
                    code = _CLIENT_FAULT_REASONS.get(reason.reason)
                    if code is not None:
                        raise InvalidRequestError(
                            f"Model '{model.ref}' cannot serve this request: {reason.detail}",
                            code=code,
                        )
                rejected.append(reason)
                continue
            survivors.append(self._candidate(model, pc, req))

        if not survivors:
            raise NoEligibleModelError(
                details={"rejected": [r.to_dict() for r in rejected]},
                message=_no_eligible_message(rejected),
            )

        ranked = strategy.rank(survivors, req, stats)
        if constraints.max_latency_ms is not None:
            for c in ranked:
                if stats.get(c.model.ref, ModelStats()).samples < LATENCY_MIN_SAMPLES:
                    c.score_inputs["latency_unverified"] = True

        fallback_on = policy.fallback.enabled and req.client_fallback is not False
        if not access.allow_cross_provider_fallback:
            dropped = [c for c in ranked[1:] if c.model.provider != ranked[0].model.provider]
            rejected += [Rejection(c.model.ref, "cross_provider_fallback_denied") for c in dropped]
            ranked = [c for c in ranked if c.model.provider == ranked[0].model.provider]
        limit = max(1, policy.fallback.max_candidates) if fallback_on else 1
        chosen = ranked[:limit]

        return RoutingDecision(
            policy=policy,
            strategy=strategy_name,
            candidates=chosen,
            rejected=rejected,
            explanation=_explain(policy, strategy_name, chosen, rejected, explicit),
        )

    # --- resolution -------------------------------------------------------------------------

    def _resolve(
        self,
        req: RoutingRequest,
        catalog: CatalogSnapshot,
        policies: Mapping[str, ResolvedPolicy],
        access: AccessRules,
    ) -> tuple[ResolvedPolicy, ModelEntry | None]:
        name = req.requested_model
        if "/" not in name and name in policies:
            return policies[name], None
        if name == "auto":
            return policies.get("default") or _builtin_auto(catalog), None
        model = catalog.resolve(name)
        if model is None:
            if catalog.is_ambiguous(name):
                raise UnknownModelError(
                    f"Model name '{name}' is ambiguous; use the 'provider/model' form.",
                    param="model",
                )
            raise UnknownModelError(f"Unknown model or alias '{name}'.", param="model")
        if not access.permits(model):
            raise ModelNotAllowedError(
                f"Model '{model.ref}' is not allowed for this project.", param="model"
            )
        base = policies.get("default")
        fallbacks = tuple(c for c in base.candidates if c.model != model.ref) if base else ()
        return (
            ResolvedPolicy(
                id=base.id if base else None,
                name=model.ref,
                strategy="explicit",
                candidates=(
                    PolicyCandidate(model.ref, priority=EXPLICIT_PRIMARY_PRIORITY),
                    *sorted(fallbacks, key=lambda c: (-c.priority, c.model)),
                ),
                constraints=base.constraints if base else RoutingConstraints(),
                fallback=base.fallback if base else FallbackConfig(enabled=False),
                retry=base.retry if base else {},
                allow_client_override=False,
                scope=base.scope if base else "builtin",
            ),
            model,
        )

    @staticmethod
    def _strategy_name(
        req: RoutingRequest, policy: ResolvedPolicy, explicit: ModelEntry | None
    ) -> str:
        if req.client_strategy is None or req.client_strategy == policy.strategy:
            return policy.strategy
        if explicit is not None or not policy.allow_client_override:
            raise InvalidRequestError(
                f"Routing policy '{policy.name}' does not allow overriding the strategy.",
                code="strategy_override_not_allowed",
                param="modelmesh.routing.strategy",
            )
        if req.client_strategy not in STRATEGIES:
            raise InvalidRequestError(
                f"Unknown routing strategy '{req.client_strategy}'.",
                param="modelmesh.routing.strategy",
            )
        return req.client_strategy

    # --- filtering --------------------------------------------------------------------------

    async def _reject_reason(
        self,
        model: ModelEntry,
        req: RoutingRequest,
        access: AccessRules,
        max_cost: Decimal | None,
        constraints: RoutingConstraints,
        stats: Mapping[str, ModelStats],
    ) -> Rejection | None:
        ref = model.ref
        max_out = req.max_output_tokens or model.default_max_output_tokens
        missing = req.required_capabilities - model.capabilities
        checks: list[tuple[bool, str, str | None]] = [
            (not access.permits(model), "access_policy", None),
            (not self._configured(model.provider), "provider_unconfigured", model.provider),
            (not model.active, "model_inactive", model.status),
            (bool(missing), "capability_missing", f"missing {sorted(missing)}"),
            (
                req.max_output_tokens is not None
                and req.max_output_tokens > model.max_output_tokens,
                "max_output_tokens",
                f"max_tokens {req.max_output_tokens} exceeds the model limit "
                f"of {model.max_output_tokens}",
            ),
            (
                req.est_input_tokens + max_out > model.context_window,
                "context_window",
                f"~{req.est_input_tokens} input + {max_out} output tokens exceeds "
                f"the {model.context_window}-token context window",
            ),
        ]
        for failed, reason, detail in checks:
            if failed:
                return Rejection(ref, reason, detail)
        if await self._breaker.is_open(ref):
            return Rejection(ref, "circuit_open", None)
        if max_cost is not None:
            if model.price is None:
                return Rejection(ref, "price_unknown", "max cost set but model has no price")
            est = estimate_max_cost(
                model.price, input_tokens=req.est_input_tokens, max_output_tokens=max_out
            )
            if est > max_cost:
                return Rejection(ref, "max_cost", f"estimated ${est:.6f} > ${max_cost}")
        if constraints.max_latency_ms is not None:
            st = stats.get(ref, ModelStats())
            if (
                st.samples >= LATENCY_MIN_SAMPLES
                and st.p95_ms is not None
                and st.p95_ms > constraints.max_latency_ms
            ):
                return Rejection(
                    ref, "max_latency", f"p95 {st.p95_ms:.0f} ms > {constraints.max_latency_ms} ms"
                )
        return None

    @staticmethod
    def _candidate(model: ModelEntry, pc: PolicyCandidate, req: RoutingRequest) -> Candidate:
        max_out = req.max_output_tokens or model.default_max_output_tokens
        return Candidate(
            model=model,
            priority=pc.priority,
            weight=pc.weight,
            timeout_s=pc.timeout_s,
            max_output_tokens=max_out,
            est_cost_usd=estimate_max_cost(
                model.price, input_tokens=req.est_input_tokens, max_output_tokens=max_out
            )
            if model.price
            else None,
        )


def _builtin_auto(catalog: CatalogSnapshot) -> ResolvedPolicy:
    """``auto`` with no 'default' policy: every active model, cheapest first."""
    return ResolvedPolicy(
        id=None,
        name="auto",
        strategy="lowest_cost",
        candidates=tuple(PolicyCandidate(m.ref) for m in catalog.models if m.active),
        scope="builtin",
    )


def _no_eligible_message(rejected: list[Rejection]) -> str:
    if not rejected:
        return "The routing policy has no candidate models."
    reasons = sorted({r.reason for r in rejected})
    return f"No eligible model is available for this request (rejected: {', '.join(reasons)})."


def _explain(
    policy: ResolvedPolicy,
    strategy: str,
    chosen: list[Candidate],
    rejected: list[Rejection],
    explicit: ModelEntry | None,
) -> str:
    primary = chosen[0]
    fallbacks = f"; fallbacks: {', '.join(c.model.ref for c in chosen[1:])}" if chosen[1:] else ""
    if explicit is not None:
        if primary.model.id == explicit.id:
            return f"requested model {explicit.ref} is eligible{fallbacks}"
        why = next((r.reason for r in rejected if r.model == explicit.ref), "unavailable")
        return f"requested model {explicit.ref} rejected ({why}); routed to {primary.model.ref}"
    detail = ""
    if primary.score_inputs:
        shown = {k: v for k, v in primary.score_inputs.items() if v is not None}
        detail = " (" + ", ".join(f"{k}={v}" for k, v in shown.items()) + ")" if shown else ""
    return (
        f"policy '{policy.name}' [{policy.scope}] strategy {strategy}: chose "
        f"{primary.model.ref}{detail}; {len(chosen)} candidate(s), {len(rejected)} rejected"
        f"{fallbacks}"
    )

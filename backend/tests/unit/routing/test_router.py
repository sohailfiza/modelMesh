from decimal import Decimal

import pytest

from app.core.errors import InvalidRequestError
from app.routing.router import (
    ModelNotAllowedError,
    NoEligibleModelError,
    Router,
    UnknownModelError,
)
from app.routing.stats import ModelStats
from app.routing.types import (
    AccessRules,
    AccessRuleSet,
    FallbackConfig,
    PolicyCandidate,
    ResolvedPolicy,
    RoutingConstraints,
    RoutingDecision,
    RoutingRequest,
)
from tests.unit.routing.helpers import FakeBreaker, FakeStats, catalog, model, rreq

CATALOG = catalog(
    model("openai/small", price=("0.1", "0.4")),
    model("openai/big", price=("2", "8"), caps=("chat", "streaming", "vision", "json_mode")),
    model("anthropic/mid", price=("1", "5"), context=200_000),
    model("gemini/tiny", price=("0.05", "0.2"), context=2_000, default_out=500),
    model("mock/echo", price=None),
    model("mock/off", status="disabled"),
)
NO_ACCESS_RULES = AccessRules()


def make_router(
    *,
    open_keys: tuple[str, ...] = (),
    stats: dict[str, ModelStats] | None = None,
    configured: tuple[str, ...] = ("openai", "anthropic", "gemini", "mock"),
) -> Router:
    return Router(
        stats=FakeStats(stats),
        breaker=FakeBreaker(open_keys),
        provider_configured=lambda p: p in configured,
    )


def policy(name: str, strategy: str, *refs: str, **kw: object) -> ResolvedPolicy:
    return ResolvedPolicy(
        id=None,
        name=name,
        strategy=strategy,
        candidates=tuple(PolicyCandidate(r, priority=len(refs) - i) for i, r in enumerate(refs)),
        scope="organization",
        **kw,  # type: ignore[arg-type]
    )


async def route(
    router: Router,
    req: RoutingRequest | None = None,
    policies: dict[str, ResolvedPolicy] | None = None,
    access: AccessRules = NO_ACCESS_RULES,
) -> RoutingDecision:
    return await router.route(
        req or rreq(), catalog=CATALOG, policies=policies or {}, access=access
    )


async def test_explicit_model() -> None:
    d = await route(make_router(), rreq("openai/small"))
    assert d.strategy == "explicit"
    assert [c.model.ref for c in d.candidates] == ["openai/small"]
    assert d.explanation == "requested model openai/small is eligible"


async def test_bare_name_resolves_when_unique() -> None:
    d = await route(make_router(), rreq("mid"))
    assert d.primary.model.ref == "anthropic/mid"


async def test_ambiguous_bare_name() -> None:
    cat = catalog(model("openai/x"), model("gemini/x"))
    with pytest.raises(UnknownModelError, match="ambiguous"):
        await make_router().route(rreq("x"), catalog=cat, policies={}, access=NO_ACCESS_RULES)


async def test_unknown_model() -> None:
    with pytest.raises(UnknownModelError):
        await route(make_router(), rreq("openai/nope"))


async def test_explicit_model_denied_by_access_policy_is_403_not_rerouted() -> None:
    access = AccessRules((AccessRuleSet(denied_providers=frozenset({"openai"})),))
    with pytest.raises(ModelNotAllowedError):
        await route(make_router(), rreq("openai/small"), access=access)


async def test_explicit_model_with_default_policy_fallbacks() -> None:
    default = policy("default", "priority", "anthropic/mid", "openai/small")
    d = await route(make_router(), rreq("openai/big"), {"default": default})
    assert [c.model.ref for c in d.candidates] == ["openai/big", "anthropic/mid", "openai/small"]


async def test_explicit_primary_circuit_open_routes_to_fallback() -> None:
    default = policy("default", "priority", "anthropic/mid")
    d = await route(
        make_router(open_keys=("openai/big",)), rreq("openai/big"), {"default": default}
    )
    assert d.primary.model.ref == "anthropic/mid"
    assert "rejected (circuit_open)" in d.explanation


async def test_explicit_primary_missing_capability_is_client_error() -> None:
    req = rreq("openai/small", required_capabilities=frozenset({"chat", "vision"}))
    with pytest.raises(InvalidRequestError) as exc:
        await route(make_router(), req, {"default": policy("default", "priority", "openai/big")})
    assert exc.value.code == "model_capability_missing"


async def test_explicit_primary_context_window_is_client_error() -> None:
    with pytest.raises(InvalidRequestError) as exc:
        await route(make_router(), rreq("gemini/tiny", est_input_tokens=1_800))
    assert exc.value.code == "context_length_exceeded"


async def test_max_tokens_above_model_limit() -> None:
    with pytest.raises(InvalidRequestError) as exc:
        await route(make_router(), rreq("openai/small", max_output_tokens=50_000))
    assert exc.value.code == "max_tokens_too_large"


async def test_alias_policy_with_lowest_cost() -> None:
    p = policy("cheap", "lowest_cost", "anthropic/mid", "openai/small", "openai/big")
    d = await route(make_router(), rreq("cheap"), {"cheap": p})
    assert [c.model.ref for c in d.candidates] == ["openai/small", "anthropic/mid", "openai/big"]
    assert "strategy lowest_cost: chose openai/small" in d.explanation


async def test_filters_record_reasons() -> None:
    p = policy(
        "all",
        "priority",
        "openai/small",
        "openai/big",
        "anthropic/mid",
        "gemini/tiny",
        "mock/off",
        "missing/model",
        "mock/echo",
    )
    access = AccessRules((AccessRuleSet(denied_models=frozenset({"openai/small"})),))
    req = rreq("all", est_input_tokens=1_900)
    d = await route(
        make_router(open_keys=("openai/big",), configured=("openai", "gemini", "mock")),
        req,
        {"all": p},
        access,
    )
    reasons = {r.model: r.reason for r in d.rejected}
    assert reasons == {
        "openai/small": "access_policy",
        "openai/big": "circuit_open",
        "anthropic/mid": "provider_unconfigured",
        "gemini/tiny": "context_window",
        "mock/off": "model_inactive",
        "missing/model": "unknown_model",
    }
    assert [c.model.ref for c in d.candidates] == ["mock/echo"]
    # nothing survives when no provider is configured
    with pytest.raises(NoEligibleModelError):
        await route(make_router(configured=()), req, {"all": p})


async def test_no_eligible_model_message_lists_reasons() -> None:
    p = policy("p", "priority", "openai/small")
    with pytest.raises(NoEligibleModelError, match="circuit_open"):
        await route(make_router(open_keys=("openai/small",)), rreq("p"), {"p": p})


async def test_max_cost_filter_and_unpriced_models() -> None:
    p = policy("p", "priority", "openai/big", "openai/small", "mock/echo")
    req = rreq("p", client_constraints=RoutingConstraints(max_cost_usd=Decimal("0.001")))
    d = await route(make_router(), req, {"p": p})
    assert [c.model.ref for c in d.candidates] == ["openai/small"]
    reasons = {r.model: r.reason for r in d.rejected}
    assert reasons == {"openai/big": "max_cost", "mock/echo": "price_unknown"}


async def test_client_constraints_only_tighten() -> None:
    p = policy(
        "p",
        "priority",
        "openai/big",
        constraints=RoutingConstraints(max_cost_usd=Decimal("0.0001")),
    )
    loose = rreq("p", client_constraints=RoutingConstraints(max_cost_usd=Decimal("100")))
    with pytest.raises(NoEligibleModelError):
        await route(make_router(), loose, {"p": p})


async def test_access_policy_cost_cap_applies() -> None:
    access = AccessRules((AccessRuleSet(max_cost_per_request_usd=Decimal("0.001")),))
    p = policy("p", "priority", "openai/big", "openai/small")
    d = await route(make_router(), rreq("p"), {"p": p}, access)
    assert [c.model.ref for c in d.candidates] == ["openai/small"]


async def test_max_latency_uses_p95_only_with_enough_samples() -> None:
    stats = {
        "openai/small": ModelStats(samples=100, p50_ms=500, p95_ms=3000),
        "openai/big": ModelStats(samples=3, p50_ms=9000, p95_ms=9000),
    }
    p = policy("p", "priority", "openai/small", "openai/big")
    req = rreq("p", client_constraints=RoutingConstraints(max_latency_ms=1000))
    d = await route(make_router(stats=stats), req, {"p": p})
    assert [c.model.ref for c in d.candidates] == ["openai/big"]
    assert d.candidates[0].score_inputs["latency_unverified"] is True
    assert d.rejected[0].reason == "max_latency"


async def test_strategy_override_requires_permission() -> None:
    p = policy("p", "priority", "openai/big", "openai/small")
    with pytest.raises(InvalidRequestError) as exc:
        await route(make_router(), rreq("p", client_strategy="lowest_cost"), {"p": p})
    assert exc.value.code == "strategy_override_not_allowed"
    allowed = policy("p", "priority", "openai/big", "openai/small", allow_client_override=True)
    d = await route(make_router(), rreq("p", client_strategy="lowest_cost"), {"p": allowed})
    assert d.strategy == "lowest_cost"
    assert d.primary.model.ref == "openai/small"


async def test_fallback_disabled_by_policy_or_client() -> None:
    p = policy("p", "priority", "openai/big", "openai/small", "anthropic/mid")
    assert len((await route(make_router(), rreq("p"), {"p": p})).candidates) == 3
    off = policy(
        "p", "priority", "openai/big", "openai/small", fallback=FallbackConfig(enabled=False)
    )
    assert len((await route(make_router(), rreq("p"), {"p": off})).candidates) == 1
    d = await route(make_router(), rreq("p", client_fallback=False), {"p": p})
    assert len(d.candidates) == 1


async def test_max_candidates_truncates() -> None:
    p = policy(
        "p",
        "priority",
        "openai/big",
        "openai/small",
        "anthropic/mid",
        fallback=FallbackConfig(max_candidates=2),
    )
    assert len((await route(make_router(), rreq("p"), {"p": p})).candidates) == 2


async def test_cross_provider_fallback_can_be_denied() -> None:
    p = policy("p", "priority", "openai/big", "anthropic/mid", "openai/small")
    access = AccessRules((AccessRuleSet(allow_cross_provider_fallback=False),))
    d = await route(make_router(), rreq("p"), {"p": p}, access)
    assert [c.model.ref for c in d.candidates] == ["openai/big", "openai/small"]
    assert {r.reason for r in d.rejected} == {"cross_provider_fallback_denied"}


async def test_org_and_project_access_rules_both_apply() -> None:
    access = AccessRules(
        (
            AccessRuleSet(allowed_providers=frozenset({"openai", "anthropic"})),
            AccessRuleSet(denied_models=frozenset({"openai/big"})),
        )
    )
    p = policy("p", "priority", "openai/big", "anthropic/mid", "gemini/tiny")
    d = await route(make_router(), rreq("p"), {"p": p}, access)
    assert [c.model.ref for c in d.candidates] == ["anthropic/mid"]


async def test_auto_without_default_policy_uses_all_active_models_cheapest_first() -> None:
    d = await route(make_router(), rreq("auto"))
    assert d.policy.scope == "builtin"
    assert d.strategy == "lowest_cost"
    assert d.primary.model.ref == "gemini/tiny"


async def test_auto_uses_default_policy_when_present() -> None:
    default = policy("default", "priority", "anthropic/mid")
    d = await route(make_router(), rreq("auto"), {"default": default})
    assert d.primary.model.ref == "anthropic/mid"


async def test_decision_serializes() -> None:
    p = policy("cheap", "lowest_cost", "openai/small", "openai/big")
    d = await route(make_router(), rreq("cheap"), {"cheap": p})
    out = d.to_dict()
    assert out["strategy"] == "lowest_cost"
    assert out["candidates"][0]["model"] == "openai/small"
    assert "est_cost_usd" in out["candidates"][0]
    assert "candidates" not in d.to_dict(verbose=False)

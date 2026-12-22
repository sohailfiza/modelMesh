"""Cache keys, per-request eligibility and the test embedder (no Redis, no Postgres)."""

from __future__ import annotations

import math
import uuid
from typing import Any

import pytest

from app.caching.embeddings import HashEmbeddingProvider, build_embedder
from app.caching.keys import context_hash, exact_key, final_user_text, generation_params, namespace
from app.caching.policy import MAX_TTL_S, CacheConfig, plan_for
from app.caching.schemas import CachePurgeIn, validate_cache_settings
from app.gateway.schemas import GatewayChatRequest

USER = {"role": "user", "content": "What is the capital of France?"}


def req(**body: Any) -> GatewayChatRequest:
    return GatewayChatRequest.model_validate({"model": "mock/echo", "messages": [USER], **body})


# --- keys --------------------------------------------------------------------------------


def test_exact_key_ignores_non_generation_fields() -> None:
    base = exact_key(req(temperature=0))
    assert exact_key(req(temperature=0, user="someone")) == base
    assert exact_key(req(temperature=0, stream=True)) == base
    assert exact_key(req(temperature=0, modelmesh={"metadata": {"a": "b"}})) == base
    assert exact_key(req(temperature=0, model="mock/lorem")) == base  # model is in the namespace


@pytest.mark.parametrize(
    "change",
    [
        {"temperature": 0.5},
        {"max_tokens": 10},
        {"seed": 1},
        {"stop": ["x"]},
        {"response_format": {"type": "json_object"}},
        {"messages": [{"role": "user", "content": "What is the capital of Spain?"}]},
    ],
)
def test_exact_key_changes_with_anything_that_changes_output(change: dict[str, Any]) -> None:
    assert exact_key(req(**{"temperature": 0, **change})) != exact_key(req(temperature=0))


def test_max_tokens_spellings_share_a_key() -> None:
    assert generation_params(req(max_completion_tokens=50)) == {"max_tokens": 50}
    assert exact_key(req(max_tokens=50)) == exact_key(req(max_completion_tokens=50))


def test_context_hash_excludes_only_the_final_message() -> None:
    other_question = req(messages=[{"role": "user", "content": "Something else entirely"}])
    assert context_hash(req()) == context_hash(other_question)
    with_system = req(messages=[{"role": "system", "content": "Be brief."}, USER])
    assert context_hash(with_system) != context_hash(req())
    assert context_hash(req(temperature=0.1)) != context_hash(req())


def test_namespace_separates_tenants_policies_and_generations() -> None:
    org, proj = uuid.uuid4(), uuid.uuid4()
    args: dict[str, Any] = {
        "organization_id": org,
        "project_id": proj,
        "requested_model": "mock/echo",
        "policy_id": None,
        "policy_version": 0,
        "strategy": "explicit",
        "generations": (0, 0),
    }
    base = namespace(**args)
    for key, value in [
        ("organization_id", uuid.uuid4()),
        ("project_id", uuid.uuid4()),
        ("requested_model", "mock/lorem"),
        ("policy_id", uuid.uuid4()),
        ("policy_version", 1),
        ("strategy", "lowest_cost"),
        ("generations", (1, 0)),
        ("generations", (0, 1)),
    ]:
        assert namespace(**{**args, key: value}) != base, key


def test_final_user_text() -> None:
    assert final_user_text(req()) == USER["content"]
    assistant_last = req(messages=[USER, {"role": "assistant", "content": "Paris"}])
    assert final_user_text(assistant_last) is None
    image = req(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                ],
            }
        ]
    )
    assert final_user_text(image) is None


# --- eligibility ---------------------------------------------------------------------------

EXACT = CacheConfig(mode="exact")
SEMANTIC = CacheConfig(mode="semantic", semantic_max_temperature=0.3)


def test_default_temperature_is_sampling_and_not_cached() -> None:
    plan = plan_for(req(), EXACT, model_cache_enabled=True)
    assert not plan.enabled
    assert plan.reason == "sampling"


def test_temperature_zero_or_seed_enables_exact() -> None:
    assert plan_for(req(temperature=0), EXACT, model_cache_enabled=True).exact
    assert plan_for(req(temperature=0.9, seed=7), EXACT, model_cache_enabled=True).exact
    allow = CacheConfig(mode="exact", exact_allow_sampling=True)
    assert plan_for(req(temperature=0.9), allow, model_cache_enabled=True).exact


def test_exact_mode_never_plans_semantic() -> None:
    plan = plan_for(req(temperature=0), EXACT, model_cache_enabled=True)
    assert plan.exact
    assert not plan.semantic


def test_semantic_conditions() -> None:
    assert plan_for(req(temperature=0.2), SEMANTIC, model_cache_enabled=True).semantic
    assert not plan_for(req(temperature=0.5), SEMANTIC, model_cache_enabled=True).semantic
    schema = {
        "type": "json_schema",
        "json_schema": {"name": "x", "schema": {"type": "object"}},
    }
    assert not plan_for(
        req(temperature=0, response_format=schema), SEMANTIC, model_cache_enabled=True
    ).semantic
    exact_required = req(temperature=0, modelmesh={"cache": {"exact_output_required": True}})
    plan = plan_for(exact_required, SEMANTIC, model_cache_enabled=True)
    assert plan.exact
    assert not plan.semantic
    assistant_last = req(temperature=0, messages=[USER, {"role": "assistant", "content": "P"}])
    assert not plan_for(assistant_last, SEMANTIC, model_cache_enabled=True).semantic


def test_off_and_opt_out() -> None:
    off = req(temperature=0, modelmesh={"cache": {"mode": "off"}})
    assert plan_for(off, EXACT, model_cache_enabled=True).reason == "mode_off"
    assert plan_for(req(temperature=0), CacheConfig(mode="off"), model_cache_enabled=True).reason
    opt_out = plan_for(req(temperature=0), EXACT, model_cache_enabled=False)
    assert not opt_out.enabled
    assert opt_out.reason == "model_opt_out"


def test_request_can_upgrade_to_semantic_and_set_ttl() -> None:
    body = req(temperature=0, modelmesh={"cache": {"mode": "semantic", "ttl_s": 60}})
    plan = plan_for(body, EXACT, model_cache_enabled=True)
    assert plan.semantic
    assert plan.ttl_s == 60


def test_config_merge_clamps_and_ignores_unknown_keys() -> None:
    cfg = CacheConfig().merged({"ttl_s": 10**9, "semantic_threshold": 0.1, "bogus": 1})
    assert cfg.ttl_s == MAX_TTL_S
    assert cfg.semantic_threshold == 0.5
    assert CacheConfig().merged({"mode": None}).mode == "exact"


def test_settings_validation() -> None:
    assert validate_cache_settings({"mode": "semantic", "ttl_s": 60}) == {
        "mode": "semantic",
        "ttl_s": 60,
    }
    with pytest.raises(ValueError, match="mode"):
        validate_cache_settings({"mode": "always"})
    with pytest.raises(ValueError, match="extra"):
        validate_cache_settings({"unknown": 1})
    with pytest.raises(ValueError, match="id is required"):
        CachePurgeIn(scope="project")
    with pytest.raises(ValueError, match="id is required"):
        CachePurgeIn(scope="organization", id=uuid.uuid4())


# --- embeddings ----------------------------------------------------------------------------


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


async def test_hash_embedder_is_normalized_and_lexically_similar() -> None:
    e = HashEmbeddingProvider()
    a, b, c = await e.embed(
        [
            "What is the capital of France?",
            "what is the capital of france",
            "Write a haiku about autumn leaves",
        ]
    )
    assert len(a) == e.dimensions == 384
    assert math.isclose(math.sqrt(sum(v * v for v in a)), 1.0, rel_tol=1e-9)
    assert _cos(a, b) == pytest.approx(1.0)  # case and punctuation do not matter
    assert _cos(a, c) < 0.5


def test_build_embedder() -> None:
    assert build_embedder("none") is None
    assert isinstance(build_embedder("hash"), HashEmbeddingProvider)
    fast = build_embedder("fastembed")
    assert fast is not None
    assert fast.state == "not_loaded"  # loading is explicit (warm_up), never at import

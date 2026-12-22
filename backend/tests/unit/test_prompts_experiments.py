"""Unit tests: prompt rendering, experiment assignment, experiment statistics and schemas."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.time import utcnow
from app.evaluation.stats import mean_difference, two_proportion_test
from app.experiments.analysis import Samples, VariantInfo, analyze
from app.experiments.assign import (
    BUCKETS,
    ActiveExperiment,
    ActiveVariant,
    bucket_of,
    pick_variant,
    unit_for,
)
from app.experiments.schemas import ExperimentCreate
from app.gateway.schemas import GatewayChatRequest, GenerationParams, PromptRef
from app.gateway.service import _prompt_defaults
from app.prompts.render import (
    RenderError,
    TemplateError,
    placeholders,
    render,
    validate_template,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "maxLength": 50},
        "tone": {"type": "string", "default": "neutral"},
        "facts": {"type": "array"},
    },
    "required": ["topic"],
}
TEMPLATE = [
    {"role": "system", "content": "Be {{tone}}."},
    {"role": "user", "content": "Explain {{ topic }} using {{facts}}."},
]


# --- rendering -----------------------------------------------------------------------------


def test_render_substitutes_and_applies_defaults() -> None:
    msgs = render(TEMPLATE, SCHEMA, {"topic": "tides", "facts": ["moon", 2]})
    assert [m.role for m in msgs] == ["system", "user"]
    assert msgs[0].content == "Be neutral."
    assert msgs[1].content == 'Explain tides using ["moon", 2].'


def test_render_is_single_pass() -> None:
    """A value that looks like a placeholder is inserted literally, never expanded."""
    msgs = render(TEMPLATE, SCHEMA, {"topic": "{{tone}}", "facts": [], "tone": "{{ topic }}"})
    assert msgs[0].content == "Be {{ topic }}."
    assert msgs[1].content == "Explain {{tone}} using []."


def test_render_rejects_bad_variables() -> None:
    with pytest.raises(RenderError, match="undeclared variables: \\['extra'\\]"):
        render(TEMPLATE, SCHEMA, {"topic": "x", "facts": [], "extra": 1})
    with pytest.raises(RenderError, match="missing variables: \\['facts', 'topic'\\]"):
        render(TEMPLATE, SCHEMA, {})
    with pytest.raises(RenderError, match="topic"):
        render(TEMPLATE, SCHEMA, {"topic": "x" * 51, "facts": []})
    with pytest.raises(RenderError, match="facts"):
        render(TEMPLATE, SCHEMA, {"topic": "x", "facts": "not a list"})


def test_validate_template() -> None:
    validate_template(TEMPLATE, SCHEMA)
    assert placeholders(TEMPLATE) == {"tone", "topic", "facts"}
    with pytest.raises(TemplateError, match="not declared"):
        validate_template([{"role": "user", "content": "{{ missing }}"}], SCHEMA)
    with pytest.raises(TemplateError, match="not a valid placeholder"):
        validate_template([{"role": "user", "content": "{{ two words }}"}], SCHEMA)
    with pytest.raises(TemplateError, match="not a valid placeholder"):
        validate_template([{"role": "user", "content": "{{topic}"}], SCHEMA)
    with pytest.raises(TemplateError, match="role"):
        validate_template([{"role": "tool", "content": "x"}], SCHEMA)
    with pytest.raises(TemplateError, match="type 'object'"):
        validate_template(TEMPLATE, {"type": "array"})
    with pytest.raises(TemplateError, match="valid JSON Schema"):
        validate_template(TEMPLATE, {"type": "object", "properties": {"topic": {"type": 5}}})
    with pytest.raises(TemplateError, match="1-64 messages"):
        validate_template([], SCHEMA)


# --- gateway request schema ----------------------------------------------------------------


def test_model_and_messages_optional_only_with_prompt() -> None:
    with pytest.raises(ValidationError, match="model is required"):
        GatewayChatRequest.model_validate({"messages": [{"role": "user", "content": "x"}]})
    with pytest.raises(ValidationError, match="at least one message"):
        GatewayChatRequest.model_validate({"model": "mock/echo", "messages": []})
    body = GatewayChatRequest.model_validate({"modelmesh": {"prompt": {"name": "greet"}}})
    assert body.model is None
    assert body.messages == []
    with pytest.raises(ValidationError, match="either version or label"):
        PromptRef.model_validate({"name": "p", "version": 1, "label": "production"})


def test_prompt_defaults_fill_only_unset_parameters() -> None:
    defaults = GenerationParams(temperature=0.2, max_tokens=50, seed=7)
    body = GatewayChatRequest.model_validate(
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "temperature": 1.0}
    )
    assert _prompt_defaults(body, defaults) == {"max_tokens": 50, "seed": 7}
    body = GatewayChatRequest.model_validate(
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "max_completion_tokens": 9}
    )
    assert "max_tokens" not in _prompt_defaults(body, defaults)


# --- assignment ----------------------------------------------------------------------------


def _variants(*weights: int) -> tuple[ActiveVariant, ...]:
    return tuple(
        ActiveVariant(uuid.uuid4(), f"v{i}", i, w, None, None) for i, w in enumerate(weights)
    )


def test_bucketing_is_deterministic_and_proportional() -> None:
    exp = uuid.UUID("01940000-0000-7000-8000-000000000001")
    assert bucket_of(exp, "user-1") == bucket_of(exp, "user-1")
    assert 0 <= bucket_of(exp, "user-1") < BUCKETS
    variants = _variants(2000, 8000)
    counts = Counter(pick_variant(variants, bucket_of(exp, f"u{i}")).name for i in range(20_000))
    assert 0.18 < counts["v0"] / 20_000 < 0.22


def test_pick_variant_boundaries() -> None:
    variants = _variants(0, 5000, 5000)
    assert pick_variant(variants, 0).name == "v1"  # a 0-weight variant receives nothing
    assert pick_variant(variants, 4999).name == "v1"
    assert pick_variant(variants, 5000).name == "v2"
    assert pick_variant(variants, BUCKETS - 1).name == "v2"


def test_unit_for() -> None:
    rid, key = uuid.uuid4(), uuid.uuid4()
    assert unit_for("request", request_id=rid, end_user=None, api_key_id=None) == str(rid)
    assert unit_for("end_user", request_id=rid, end_user="u1", api_key_id=key) == "u1"
    assert unit_for("end_user", request_id=rid, end_user=None, api_key_id=key) is None
    assert unit_for("api_key", request_id=rid, end_user="u1", api_key_id=key) == str(key)
    assert unit_for("api_key", request_id=rid, end_user="u1", api_key_id=None) is None


def test_experiment_matching_and_window() -> None:
    now = utcnow()
    exp = ActiveExperiment(
        uuid.uuid4(), "default", "greet", "request", now - timedelta(hours=1), now, _variants(10000)
    )
    assert exp.matches("default", "greet")
    assert not exp.matches("default", None)
    assert not exp.matches("fast", "greet")
    assert exp.specificity == 2
    assert exp.in_window(now - timedelta(minutes=1))
    assert not exp.in_window(now)  # ends_at is exclusive
    assert not exp.in_window(now - timedelta(hours=2))


# --- statistics ----------------------------------------------------------------------------


def test_two_proportion_test() -> None:
    same = two_proportion_test(10, 100, 10, 100, 0.05)
    assert same["diff"] == 0
    assert same["p_value"] == pytest.approx(1.0)
    # 10/100 vs 30/100: z ≈ 3.54, p ≈ 0.0004.
    diff = two_proportion_test(10, 100, 30, 100, 0.05)
    assert diff["diff"] == pytest.approx(0.2)
    assert diff["p_value"] == pytest.approx(0.0004, abs=0.0002)
    assert diff["ci"][0] > 0
    assert two_proportion_test(0, 50, 0, 50, 0.05)["p_value"] == 1.0
    assert two_proportion_test(0, 0, 1, 1, 0.05)["p_value"] is None


def test_mean_difference() -> None:
    a = [100.0 + (i % 7) for i in range(200)]
    b = [80.0 + (i % 7) for i in range(200)]
    out = mean_difference(a, b, 0.05)
    assert out["diff"] == pytest.approx(-20.0)
    assert out["ci"][1] < 0
    assert mean_difference([], b, 0.05) == {"diff": None, "ci": None}


# --- analysis ------------------------------------------------------------------------------


def _info(*names: str) -> list[VariantInfo]:
    return [
        VariantInfo(uuid.uuid4(), n, i, 10000 // len(names), None, None)
        for i, n in enumerate(names)
    ]


def _samples(n: int, errors: int, latency: float, cost: float = 0.001) -> Samples:
    ok = n - errors
    return Samples(
        n=n,
        errors=errors,
        latency=[latency + (i % 5) for i in range(ok)],
        cost=[cost] * ok,
    )


def test_analysis_needs_enough_samples() -> None:
    info = _info("control", "treatment")
    data = {info[0].id: _samples(50, 25, 100), info[1].id: _samples(50, 0, 100)}
    out = analyze(info, data, primary_metric="error_rate", min_samples=200, alpha=0.05)
    assert out["status"] == "insufficient_data"
    assert out["winner"] is None
    assert out["comparisons"][0]["metrics"]["error_rate"]["verdict"] == "insufficient_data"


def test_analysis_declares_winner_on_primary_metric() -> None:
    info = _info("control", "treatment")
    data = {info[0].id: _samples(400, 60, 300), info[1].id: _samples(400, 12, 200)}
    out = analyze(info, data, primary_metric="error_rate", min_samples=200, alpha=0.05)
    assert out["status"] == "winner"
    assert out["winner"] == "treatment"
    latency = out["comparisons"][0]["metrics"]["latency_ms"]
    assert latency["verdict"] == "variant_better"
    assert out["variants"][0]["error_rate"] == pytest.approx(0.15)
    codes = {lim["code"] for lim in out["limitations"]}
    assert "live_traffic" in codes
    assert "interim_result" not in codes

    worse = analyze(
        info,
        {info[0].id: _samples(400, 12, 200), info[1].id: _samples(400, 60, 300)},
        primary_metric="latency_ms",
        min_samples=200,
        alpha=0.05,
        running=True,
    )
    assert worse["status"] == "winner"
    assert worse["winner"] == "control"
    assert "interim_result" in {lim["code"] for lim in worse["limitations"]}


def test_analysis_no_difference_and_bonferroni() -> None:
    info = _info("control", "b", "c")
    data = {v.id: _samples(300, 30, 200) for v in info}
    out = analyze(info, data, primary_metric="error_rate", min_samples=200, alpha=0.05)
    assert out["status"] == "no_significant_difference"
    assert out["alpha_per_comparison"] == pytest.approx(0.025)
    assert "multiple_comparisons" in {lim["code"] for lim in out["limitations"]}


def test_feedback_higher_is_better() -> None:
    info = _info("control", "treatment")
    low = Samples(n=300, feedback=[0.2 + 0.1 * (i % 3) for i in range(300)])
    high = Samples(n=300, feedback=[0.6 + 0.1 * (i % 3) for i in range(300)])
    out = analyze(
        info,
        {info[0].id: low, info[1].id: high},
        primary_metric="feedback_score",
        min_samples=200,
        alpha=0.05,
    )
    assert out["winner"] == "treatment"


# --- experiment schema ---------------------------------------------------------------------


def test_experiment_create_validation() -> None:
    base: dict[str, Any] = {
        "name": "e",
        "match": {"model": "default"},
        "variants": [{"name": "a", "weight": 5000}, {"name": "b", "weight": 5000, "model": "x"}],
    }
    ExperimentCreate.model_validate(base)
    with pytest.raises(ValidationError, match="sum to 10000"):
        ExperimentCreate.model_validate(
            {**base, "variants": [{"name": "a", "weight": 1}, {"name": "b", "weight": 1}]}
        )
    with pytest.raises(ValidationError, match="unique"):
        ExperimentCreate.model_validate(
            {**base, "variants": [{"name": "a", "weight": 5000}, {"name": "a", "weight": 5000}]}
        )
    with pytest.raises(ValidationError, match=r"needs match\.prompt"):
        ExperimentCreate.model_validate(
            {
                **base,
                "variants": [
                    {"name": "a", "weight": 5000},
                    {"name": "b", "weight": 5000, "prompt_version": 2},
                ],
            }
        )
    with pytest.raises(ValidationError, match="model, a prompt or both"):
        ExperimentCreate.model_validate({**base, "match": {}})
    now = utcnow()
    with pytest.raises(ValidationError, match="ends_at"):
        ExperimentCreate.model_validate({**base, "starts_at": now, "ends_at": now})

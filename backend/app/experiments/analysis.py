"""Experiment results (LLD §11): per-variant metrics from the recorded assignments, each
variant compared with the control (ordinal 0), and a verdict on the primary metric that names a
winner only with enough samples and a significant difference.

- error_rate: two-proportion z-test.
- latency_ms, cost_usd (successful requests) and feedback_score: bootstrap CI of the difference
  in means; significant when the CI excludes 0.
- With more than one non-control variant, the per-comparison alpha is Bonferroni-corrected.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import ExperimentAssignment, RequestFeedback, RequestLog
from app.evaluation.stats import (
    describe,
    mean_difference,
    percentile,
    two_proportion_test,
    wilson,
)

MAX_ROWS = 500_000  # assignments analysed per experiment; beyond this the report says truncated
LOWER_IS_BETTER = {
    "error_rate": True,
    "latency_ms": True,
    "cost_usd": True,
    "feedback_score": False,
}


@dataclass(frozen=True, slots=True)
class VariantInfo:
    id: uuid.UUID
    name: str
    ordinal: int
    weight: int
    model: str | None
    prompt_version_id: uuid.UUID | None


@dataclass(slots=True)
class Samples:
    n: int = 0
    errors: int = 0
    latency: list[float] = field(default_factory=list)  # successful requests
    cost: list[float] = field(default_factory=list)  # successful requests with a known cost
    feedback: list[float] = field(default_factory=list)


async def load_samples(
    session: AsyncSession, experiment_id: uuid.UUID
) -> tuple[dict[uuid.UUID, Samples], bool]:
    a, r, f = ExperimentAssignment, RequestLog, RequestFeedback
    rows = (
        await session.execute(
            select(a.variant_id, r.status, r.latency_ms, r.cost_usd, f.score)
            .join(r, r.id == a.request_id)
            .outerjoin(f, f.request_id == a.request_id)
            .where(a.experiment_id == experiment_id)
            .order_by(a.created_at)
            .limit(MAX_ROWS + 1)
        )
    ).all()
    truncated = len(rows) > MAX_ROWS
    out: dict[uuid.UUID, Samples] = {}
    for variant_id, status, latency, cost, score in rows[:MAX_ROWS]:
        s = out.setdefault(variant_id, Samples())
        s.n += 1
        if status != "success":
            s.errors += 1
        else:
            s.latency.append(float(latency))
            if cost is not None:
                s.cost.append(float(cost))
        if score is not None:
            s.feedback.append(float(score))
    return out, truncated


def _summary(s: Samples) -> dict[str, Any]:
    ci = wilson(s.errors, s.n)
    latency = describe(s.latency)
    return {
        "n": s.n,
        "errors": s.errors,
        "error_rate": s.errors / s.n if s.n else None,
        "error_rate_ci95": list(ci) if ci else None,
        "latency_ms": {
            **latency,
            "p50": percentile(s.latency, 50),
            "p95": percentile(s.latency, 95),
        },
        "cost_usd": {**describe(s.cost), "total": sum(s.cost)},
        "feedback_score": describe(s.feedback),
    }


def _metric_values(s: Samples, metric: str) -> list[float]:
    return {"latency_ms": s.latency, "cost_usd": s.cost, "feedback_score": s.feedback}[metric]


def _primary_mean(s: Samples, metric: str) -> float:
    if metric == "error_rate":
        return s.errors / s.n if s.n else 0.0
    values = _metric_values(s, metric)
    return sum(values) / len(values) if values else 0.0


def _compare(
    metric: str, control: Samples, variant: Samples, min_samples: int, alpha: float
) -> dict[str, Any]:
    if metric == "error_rate":
        n_c, n_v = control.n, variant.n
        test = two_proportion_test(control.errors, n_c, variant.errors, n_v, alpha)
        significant = test["p_value"] is not None and test["p_value"] < alpha
        out: dict[str, Any] = {"n": [n_c, n_v], **test}
    else:
        values_c, values_v = _metric_values(control, metric), _metric_values(variant, metric)
        n_c, n_v = len(values_c), len(values_v)
        test = mean_difference(values_c, values_v, alpha)
        ci = test["ci"]
        significant = ci is not None and (ci[0] > 0 or ci[1] < 0)
        out = {"n": [n_c, n_v], **test}
    if min(n_c, n_v) < min_samples:
        out["verdict"] = "insufficient_data"
    elif not significant:
        out["verdict"] = "no_significant_difference"
    else:
        variant_lower = out["diff"] < 0
        out["verdict"] = (
            "variant_better" if variant_lower == LOWER_IS_BETTER[metric] else "control_better"
        )
    return out


def analyze(
    variants: list[VariantInfo],
    samples: dict[uuid.UUID, Samples],
    *,
    primary_metric: str,
    min_samples: int,
    alpha: float,
    truncated: bool = False,
    running: bool = False,
) -> dict[str, Any]:
    ordered = sorted(variants, key=lambda v: v.ordinal)
    control, others = ordered[0], ordered[1:]
    comparisons_count = max(1, len(others))
    alpha_each = alpha / comparisons_count
    data = {v.id: samples.get(v.id, Samples()) for v in ordered}

    comparisons: list[dict[str, Any]] = []
    for v in others:
        per_metric = {
            m: _compare(m, data[control.id], data[v.id], min_samples, alpha_each)
            for m in LOWER_IS_BETTER
        }
        comparisons.append({"control": control.name, "variant": v.name, "metrics": per_metric})

    primary = [c["metrics"][primary_metric]["verdict"] for c in comparisons]
    winner: str | None = None
    if not comparisons or "insufficient_data" in primary:
        status = "insufficient_data"
    elif "variant_better" in primary:
        by_name = {v.name: data[v.id] for v in others}
        better = [
            c["variant"]
            for c in comparisons
            if c["metrics"][primary_metric]["verdict"] == "variant_better"
        ]
        pick = min if LOWER_IS_BETTER[primary_metric] else max
        winner = pick(better, key=lambda name: _primary_mean(by_name[name], primary_metric))
        status = "winner"
    elif all(v == "control_better" for v in primary):
        winner = control.name
        status = "winner"
    elif all(v == "no_significant_difference" for v in primary):
        status = "no_significant_difference"
    else:
        status = "inconclusive"

    limitations: list[dict[str, str]] = []
    if len(others) > 1:
        limitations.append(
            {
                "code": "multiple_comparisons",
                "detail": f"{len(others)} variants are compared with the control; each test "
                f"uses alpha {alpha_each:.4g} (Bonferroni).",
            }
        )
    if running:
        limitations.append(
            {
                "code": "interim_result",
                "detail": "The experiment is still running. Checking results repeatedly and "
                "stopping at the first significant result inflates false positives; decide the "
                "sample size in advance and complete the experiment before acting on it.",
            }
        )
    if truncated:
        limitations.append(
            {
                "code": "truncated",
                "detail": f"Only the first {MAX_ROWS} assignments were analysed.",
            }
        )
    if primary_metric != "feedback_score" and any(
        0 < len(d.feedback) < min_samples for d in data.values()
    ):
        limitations.append(
            {
                "code": "sparse_feedback",
                "detail": "Some variants have fewer feedback scores than the minimum sample "
                "size; feedback comparisons are descriptive only.",
            }
        )
    limitations.append(
        {
            "code": "live_traffic",
            "detail": "Latency and cost come from live traffic and include provider-side "
            "variation over time; variants run concurrently, which controls for that only "
            "partly.",
        }
    )

    return {
        "primary_metric": primary_metric,
        "alpha": alpha,
        "alpha_per_comparison": alpha_each,
        "min_samples_per_variant": min_samples,
        "status": status,
        "winner": winner,
        "variants": [
            {
                "name": v.name,
                "ordinal": v.ordinal,
                "weight": v.weight,
                "model": v.model,
                "prompt_version_id": str(v.prompt_version_id) if v.prompt_version_id else None,
                **_summary(data[v.id]),
            }
            for v in ordered
        ],
        "comparisons": comparisons,
        "limitations": limitations,
    }

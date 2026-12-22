"""Run report: per-target aggregates, pairwise comparisons and limitations (LLD §12.4).

Built from persisted results only. Errored results count toward the failure rate and are
excluded from metric aggregates (the excluded count is reported next to each metric).
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.core.time import utcnow
from app.evaluation import stats
from app.evaluation.metrics import get_metric


@dataclass(frozen=True, slots=True)
class ResultRow:
    target_id: uuid.UUID
    case_id: uuid.UUID
    repetition: int
    ok: bool
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    provider: str | None
    usage_source: str | None
    scores: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TargetInfo:
    id: uuid.UUID
    label: str
    model: str


def _metric_stats(name: str, rows: Sequence[ResultRow], errors: int) -> dict[str, Any]:
    metric = get_metric(name)
    scored = [r.scores[name] for r in rows if name in r.scores]
    values = [float(s["value"]) for s in scored if s.get("value") is not None]
    out: dict[str, Any] = {
        "kind": metric.kind,
        "model_graded": metric.model_graded,
        **stats.describe(values),
        "unscored": len(scored) - len(values),
        "errors_excluded": errors,
    }
    passed = [s["passed"] for s in scored if s.get("passed") is not None]
    if passed:
        k = sum(1 for p in passed if p)
        ci = stats.wilson(k, len(passed))
        out["pass_rate"] = k / len(passed)
        out["pass_ci95"] = [ci[0], ci[1]] if ci else None
    return out


def _judge_cost(rows: Sequence[ResultRow]) -> Decimal:
    total = Decimal(0)
    for r in rows:
        cost = r.scores.get("llm_judge", {}).get("details", {}).get("judge_cost_usd")
        if cost:
            total += Decimal(cost)
    return total


def _target_summary(t: TargetInfo, rows: Sequence[ResultRow], metrics: list[str]) -> dict[str, Any]:
    ok = [r for r in rows if r.ok]
    errors = len(rows) - len(ok)
    latencies = [float(r.latency_ms) for r in ok if r.latency_ms is not None]
    cost = sum((r.cost_usd for r in rows if r.cost_usd is not None), Decimal(0))
    return {
        "target_id": str(t.id),
        "label": t.label,
        "model": t.model,
        "providers": sorted({r.provider for r in ok if r.provider}),
        "results": len(rows),
        "errors": errors,
        "failure_rate": errors / len(rows) if rows else None,
        "latency_ms": {
            "p50": stats.percentile(latencies, 50),
            "p95": stats.percentile(latencies, 95),
            "mean": sum(latencies) / len(latencies) if latencies else None,
        },
        "tokens": {
            "input": sum(r.input_tokens or 0 for r in rows),
            "output": sum(r.output_tokens or 0 for r in rows),
        },
        "estimated_usage_results": sum(1 for r in rows if r.usage_source == "estimated"),
        "cost_usd": str(cost),
        "cost_per_success_usd": str(cost / len(ok)) if ok else None,
        "judge_cost_usd": str(_judge_cost(rows)),
        "metrics": {m: _metric_stats(m, ok, errors) for m in metrics},
    }


def _compare(
    metric: str,
    a: TargetInfo,
    b: TargetInfo,
    by_target: dict[uuid.UUID, dict[tuple[uuid.UUID, int], ResultRow]],
) -> dict[str, Any]:
    kind = get_metric(metric).kind
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for key, ra in by_target[a.id].items():
        rb = by_target[b.id].get(key)
        if rb is None or not (ra.ok and rb.ok):
            continue
        sa, sb = ra.scores.get(metric), rb.scores.get(metric)
        if not sa or not sb or sa.get("value") is None or sb.get("value") is None:
            continue
        if kind == "binary" and (sa.get("passed") is None or sb.get("passed") is None):
            continue
        pairs.append((sa, sb))
    out: dict[str, Any] = {
        "metric": metric,
        "a": a.label,
        "b": b.label,
        "kind": kind,
        "n_paired": len(pairs),
    }
    if kind == "binary":
        only_a = sum(1 for sa, sb in pairs if sa["passed"] and not sb["passed"])
        only_b = sum(1 for sa, sb in pairs if sb["passed"] and not sa["passed"])
        p = stats.mcnemar_exact(only_a, only_b)
        out.update(
            {
                "only_a_passed": only_a,
                "only_b_passed": only_b,
                "p_value": p,
                "test": "exact McNemar",
            }
        )
        significant = p < stats.ALPHA
        direction = only_a - only_b
    else:
        diff = stats.paired_difference(
            [float(sa["value"]) for sa, _ in pairs], [float(sb["value"]) for _, sb in pairs]
        )
        out.update(
            {
                "mean_diff": diff["mean_diff"],
                "ci95": diff["ci95"],
                "test": "paired bootstrap of the mean difference (a - b)",
            }
        )
        ci = diff["ci95"]
        significant = ci is not None and (ci[0] > 0 or ci[1] < 0)
        direction = 0 if diff["mean_diff"] is None else (1 if diff["mean_diff"] > 0 else -1)
    if len(pairs) < stats.MIN_PAIRED:
        out["verdict"] = "insufficient_data"
    elif not significant or direction == 0:
        out["verdict"] = "no_significant_difference"
    else:
        out["verdict"] = "a_better" if direction > 0 else "b_better"
    return out


def _limitations(
    targets: Sequence[TargetInfo],
    rows: Sequence[ResultRow],
    summaries: list[dict[str, Any]],
    metrics: list[str],
    n_cases: int,
    repetitions: int,
    stop_reason: str | None,
) -> dict[str, Any]:
    lim: dict[str, Any] = {}
    if n_cases * repetitions < stats.MIN_PAIRED:
        lim["low_sample"] = (
            f"{n_cases * repetitions} results per target; comparisons need at least "
            f"{stats.MIN_PAIRED} paired results to declare a difference."
        )
    if stop_reason:
        lim["incomplete"] = stop_reason
    if "llm_judge" in metrics:
        judge_rows = [r.scores["llm_judge"] for r in rows if "llm_judge" in r.scores]
        details = [s.get("details", {}) for s in judge_rows]
        judge_providers = {d.get("judge_provider") for d in details if d.get("judge_provider")}
        lim["model_graded"] = (
            "llm_judge scores are the judge model's opinion, not ground truth; they are reported "
            "separately from deterministic metrics."
        )
        same = [s["label"] for s in summaries if judge_providers & set(s["providers"])]
        if same:
            lim["self_preference_risk"] = same
        no_ref = sum(1 for d in details if d.get("reference_used") is False)
        if no_ref:
            lim["judge_without_reference"] = no_ref
        parse_failures = sum(1 for d in details if "parse_error" in d)
        if parse_failures:
            lim["judge_parse_failures"] = parse_failures
    estimated = sum(s["estimated_usage_results"] for s in summaries)
    if estimated:
        lim["estimated_usage"] = (
            f"{estimated} results used estimated token counts (provider reported none)."
        )
    if len(targets) > 2 or len(metrics) > 1:
        lim["multiple_comparisons"] = (
            "Each comparison is tested at alpha = 0.05 without correction for the number of "
            "comparisons."
        )
    return lim


def build_report(
    *,
    status: str,
    targets: Sequence[TargetInfo],
    rows: Sequence[ResultRow],
    metrics: list[str],
    n_cases: int,
    repetitions: int,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    by_target: dict[uuid.UUID, dict[tuple[uuid.UUID, int], ResultRow]] = {t.id: {} for t in targets}
    for r in rows:
        by_target.setdefault(r.target_id, {})[(r.case_id, r.repetition)] = r
    summaries = [_target_summary(t, list(by_target[t.id].values()), metrics) for t in targets]
    comparisons = [
        _compare(m, a, b, by_target) for a, b in itertools.combinations(targets, 2) for m in metrics
    ]
    return {
        "generated_at": utcnow().isoformat(),
        "status": status,
        "cases": n_cases,
        "repetitions": repetitions,
        "results": len(rows),
        "targets": summaries,
        "comparisons": comparisons,
        "limitations": _limitations(
            targets, rows, summaries, metrics, n_cases, repetitions, stop_reason
        ),
        "methodology": {
            "confidence_intervals": (
                f"95 % percentile bootstrap, {stats.BOOTSTRAP_RESAMPLES} resamples, "
                f"seed {stats.SEED}; Wilson interval for pass rates"
            ),
            "binary_comparison": "exact McNemar test on discordant pairs",
            "continuous_comparison": "paired bootstrap CI of the mean difference",
            "alpha": stats.ALPHA,
            "min_paired_for_verdict": stats.MIN_PAIRED,
            "pairing": "same case and repetition; pairs where either side errored are excluded",
        },
    }

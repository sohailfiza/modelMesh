"""Metric registry (LLD §12.2).

A metric scores one target output for one case and returns ``MetricScore(value, passed,
details)``. ``value`` is 0/1 for binary metrics and a real number for continuous ones; ``None``
means "could not be scored" (missing reference, embedder unavailable, judge parse failure) and
is excluded from aggregates, with the count reported. New metrics register with ``@register``.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.caching.embeddings import EmbeddingProvider
from app.evaluation import judge as judge_prompt
from app.providers.schemas import ChatMessage

MetricKind = Literal["binary", "continuous"]
MAX_SCORED_CHARS = 50_000  # outputs are truncated before regex/JSON scoring


@dataclass(frozen=True, slots=True)
class MetricScore:
    value: float | None
    passed: bool | None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "passed": self.passed, "details": self.details}


@dataclass(frozen=True, slots=True)
class JudgeCall:
    content: str
    request_id: str
    provider: str | None
    model_ref: str | None
    cost_usd: Decimal | None


@dataclass(slots=True)
class MetricServices:
    """What metrics may use beyond the case and the output."""

    embedder: EmbeddingProvider | None = None
    # Runs a chat request (as dicts) through the evaluation path; raises AppError on failure.
    complete: Callable[[str, list[dict[str, Any]]], Awaitable[JudgeCall]] | None = None


@dataclass(frozen=True, slots=True)
class ScoringInput:
    messages: list[ChatMessage]
    reference: Any
    output: str


class MetricConfigError(ValueError):
    pass


class Metric(ABC):
    name: ClassVar[str]
    kind: ClassVar[MetricKind]
    description: ClassVar[str]
    requires_reference: ClassVar[bool] = False
    model_graded: ClassVar[bool] = False

    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid")

    def parse_config(self, raw: dict[str, Any]) -> BaseModel:
        try:
            return self.Config.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first["loc"]) or "config"
            raise MetricConfigError(f"{self.name}: {loc}: {first['msg']}") from exc

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "requires_reference": self.requires_reference,
            "model_graded": self.model_graded,
            "config_schema": self.Config.model_json_schema(),
        }

    @abstractmethod
    async def score(
        self, data: ScoringInput, cfg: Any, services: MetricServices
    ) -> MetricScore: ...


REGISTRY: dict[str, Metric] = {}


def register(cls: type[Metric]) -> type[Metric]:
    REGISTRY[cls.name] = cls()
    return cls


def get_metric(name: str) -> Metric:
    try:
        return REGISTRY[name]
    except KeyError:
        raise MetricConfigError(
            f"unknown metric '{name}'; available: {', '.join(sorted(REGISTRY))}"
        ) from None


# --- helpers ------------------------------------------------------------------------------


def reference_text(reference: Any) -> str | None:
    if isinstance(reference, str):
        return reference
    if isinstance(reference, (int, float)) and not isinstance(reference, bool):
        return str(reference)
    if isinstance(reference, dict) and isinstance(reference.get("text"), str):
        return str(reference["text"])
    return None


def normalize_text(text: str, *, strip_punctuation: bool = False) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    if strip_punctuation:
        text = "".join(ch for ch in text if not unicodedata.category(ch).startswith("P"))
    return " ".join(text.split())


_FENCE = re.compile(r"^\s*```[a-zA-Z0-9]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def strip_fences(text: str) -> str:
    m = _FENCE.match(text)
    return m.group(1) if m else text


def _binary(ok: bool, **details: Any) -> MetricScore:
    return MetricScore(1.0 if ok else 0.0, ok, details)


def _unscorable(reason: str) -> MetricScore:
    return MetricScore(None, None, {"unscored": reason})


# --- deterministic metrics -----------------------------------------------------------------


@register
class ExactMatch(Metric):
    name = "exact_match"
    kind = "binary"
    description = "Output equals the reference text (after optional normalization)."
    requires_reference = True

    class Config(Metric.Config):
        normalize: bool = Field(True, description="Unicode NFKC, case-fold, collapse whitespace.")
        strip_punctuation: bool = False

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        ref = reference_text(data.reference)
        if ref is None:
            return _unscorable("no text reference")
        out = data.output
        if cfg.normalize:
            out = normalize_text(out, strip_punctuation=cfg.strip_punctuation)
            ref = normalize_text(ref, strip_punctuation=cfg.strip_punctuation)
        return _binary(out == ref)


@register
class Contains(Metric):
    name = "contains"
    kind = "binary"
    description = "Output contains the reference text."
    requires_reference = True

    class Config(Metric.Config):
        case_sensitive: bool = False

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        ref = reference_text(data.reference)
        if ref is None:
            return _unscorable("no text reference")
        out = data.output
        if not cfg.case_sensitive:
            out, ref = normalize_text(out), normalize_text(ref)
        return _binary(ref in out)


@register
class RegexMatch(Metric):
    name = "regex_match"
    kind = "binary"
    description = "Output matches a regular expression (Python syntax)."

    class Config(Metric.Config):
        pattern: str = Field(min_length=1, max_length=500)
        ignore_case: bool = False
        full_match: bool = False

        @field_validator("pattern")
        @classmethod
        def _compiles(cls, v: str) -> str:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"invalid regular expression: {exc}") from exc
            return v

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        rx = re.compile(cfg.pattern, re.IGNORECASE if cfg.ignore_case else 0)
        text = data.output[:MAX_SCORED_CHARS]
        found = rx.fullmatch(text) if cfg.full_match else rx.search(text)
        return _binary(found is not None)


@register
class JsonValid(Metric):
    name = "json_valid"
    kind = "binary"
    description = "Output parses as JSON."

    class Config(Metric.Config):
        strip_code_fences: bool = True

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        text = data.output[:MAX_SCORED_CHARS]
        if cfg.strip_code_fences:
            text = strip_fences(text)
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return _binary(False, error=exc.msg)
        return _binary(True)


@register
class JsonSchemaMetric(Metric):
    name = "json_schema"
    kind = "binary"
    description = "Output is JSON that validates against a JSON Schema (draft 2020-12)."

    class Config(Metric.Config):
        model_config = ConfigDict(extra="forbid", populate_by_name=True)
        schema_: dict[str, Any] = Field(alias="schema")
        strip_code_fences: bool = True

        @field_validator("schema_")
        @classmethod
        def _valid_schema(cls, v: dict[str, Any]) -> dict[str, Any]:
            try:
                Draft202012Validator.check_schema(v)
            except SchemaError as exc:
                raise ValueError(f"invalid JSON Schema: {exc.message}") from exc
            return v

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        text = data.output[:MAX_SCORED_CHARS]
        if cfg.strip_code_fences:
            text = strip_fences(text)
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            return _binary(False, error=f"not JSON: {exc.msg}")
        error = next(iter(Draft202012Validator(cfg.schema_).iter_errors(doc)), None)
        if error is not None:
            path = "/".join(str(p) for p in error.absolute_path)
            return _binary(False, error=error.message[:300], path=path)
        return _binary(True)


_NUMBER = re.compile(r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?")


def first_number(text: str) -> float | None:
    m = _NUMBER.search(text)
    return float(m.group(0).replace(",", "")) if m else None


@register
class NumericTolerance(Metric):
    name = "numeric_tolerance"
    kind = "binary"
    description = "The first number in the output is within a tolerance of the reference number."
    requires_reference = True

    class Config(Metric.Config):
        abs_tol: float = Field(0.0, ge=0)
        rel_tol: float = Field(0.0, ge=0, le=1)

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        ref = data.reference
        if isinstance(ref, str):
            ref = first_number(ref)
        if not isinstance(ref, (int, float)) or isinstance(ref, bool):
            return _unscorable("no numeric reference")
        got = first_number(data.output[:MAX_SCORED_CHARS])
        if got is None:
            return _binary(False, parsed=None)
        ok = math.isclose(got, float(ref), rel_tol=cfg.rel_tol, abs_tol=cfg.abs_tol)
        return _binary(ok, parsed=got)


# --- model-based metrics -------------------------------------------------------------------


@register
class SemanticSimilarity(Metric):
    name = "semantic_similarity"
    kind = "continuous"
    description = (
        "Cosine similarity between embeddings of the output and the reference (local embedding "
        "model). Optional threshold turns it into pass/fail."
    )
    requires_reference = True

    class Config(Metric.Config):
        threshold: float | None = Field(None, ge=0, le=1)

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        ref = reference_text(data.reference)
        if ref is None:
            return _unscorable("no text reference")
        embedder = services.embedder
        if embedder is None or embedder.state != "ready":
            return _unscorable(f"embedder {embedder.state if embedder else 'disabled'}")
        out_vec, ref_vec = await embedder.embed([data.output[:MAX_SCORED_CHARS], ref])
        sim = sum(a * b for a, b in zip(out_vec, ref_vec, strict=True))
        sim = max(-1.0, min(1.0, sim))
        passed = None if cfg.threshold is None else sim >= cfg.threshold
        return MetricScore(round(sim, 6), passed, {"embedding_model": embedder.model_id})


@register
class LLMJudge(Metric):
    name = "llm_judge"
    kind = "continuous"
    description = (
        "A judge model scores the output 1-5 against a rubric. Model-graded: an opinion of "
        "the judge model, not ground truth."
    )
    model_graded = True

    class Config(Metric.Config):
        model: str = Field(min_length=1, max_length=200)
        criteria: str = Field(min_length=1, max_length=4000)
        anchors: dict[int, str] | None = Field(
            None, description="Score descriptions for 1..5; defaults are used when omitted."
        )
        pass_score: int = Field(4, ge=1, le=5)
        require_reference: bool = False

        @field_validator("anchors")
        @classmethod
        def _all_scores(cls, v: dict[int, str] | None) -> dict[int, str] | None:
            if v is not None and set(v) != {1, 2, 3, 4, 5}:
                raise ValueError("anchors must describe exactly the scores 1, 2, 3, 4 and 5")
            return v

    async def score(self, data: ScoringInput, cfg: Config, services: MetricServices) -> MetricScore:
        if services.complete is None:
            return _unscorable("judge unavailable")
        ref = reference_text(data.reference)
        if cfg.require_reference and ref is None:
            return _unscorable("no text reference")
        anchors = cfg.anchors or judge_prompt.DEFAULT_ANCHORS
        messages = judge_prompt.build_messages(
            criteria=cfg.criteria,
            anchors=anchors,
            conversation=data.messages,
            reference=ref,
            answer=data.output[:MAX_SCORED_CHARS],
        )
        call = await services.complete(cfg.model, messages)
        details: dict[str, Any] = {
            "judge_model": call.model_ref,
            "judge_provider": call.provider,
            "judge_request_id": call.request_id,
            "judge_cost_usd": str(call.cost_usd) if call.cost_usd is not None else None,
            "prompt_version": judge_prompt.JUDGE_PROMPT_VERSION,
            "rubric_hash": judge_prompt.rubric_hash(cfg.criteria, anchors, cfg.pass_score),
            "reference_used": ref is not None,
        }
        try:
            verdict, rationale = judge_prompt.parse_verdict(call.content)
        except judge_prompt.JudgeParseError as exc:
            return MetricScore(None, None, {**details, "parse_error": str(exc)})
        return MetricScore(
            float(verdict), verdict >= cfg.pass_score, {**details, "rationale": rationale}
        )

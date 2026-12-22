"""Chat completion orchestration (LLD §9).

validate -> resolve prompt -> assign experiment -> render prompt -> idempotency -> route -> rate
limits -> response cache (a hit returns here, with no provider call, usage or budget
reservation) -> execute (budget reservation per candidate, retry / breaker / fallback) -> usage &
cost -> settle limits and budget -> request log (with the experiment assignment) -> cache store
-> respond.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import anyio

from app.billing.pricing import compute_cost
from app.billing.tokens import estimate_input_tokens, estimate_text_tokens
from app.caching.service import CacheLookup, ResponseCache
from app.caching.store import CachedResponse
from app.catalog.snapshot import CatalogCache, ModelEntry
from app.core.errors import (
    AppError,
    BudgetExceededError,
    GatewayTimeoutError,
    InvalidRequestError,
    PermissionDeniedError,
)
from app.core.settings import Settings
from app.experiments.assign import Assignment, ExperimentAssigner
from app.gateway.admission import AdmissionControl, BudgetSession
from app.gateway.errors import execution_error
from app.gateway.idempotency import IdempotencyStore, StoredResponse, fingerprint
from app.gateway.payloads import PayloadPolicy, PayloadPolicyStore, build_record
from app.gateway.request_log import RequestLogEntry, RequestLogWriter, UsageRow
from app.gateway.responses import (
    SSE_DONE,
    SSE_PING,
    chunk_body,
    completion_body,
    finish_reason,
    sse,
    usage_body,
)
from app.gateway.schemas import GatewayChatRequest, GenerationParams
from app.observability.logging import get_logger
from app.observability.metrics import (
    BUDGET_THRESHOLD_CROSSINGS,
    COST_USD,
    GATEWAY_OVERHEAD,
    GATEWAY_REQUESTS,
    ROUTING_DECISIONS,
    ROUTING_REJECTIONS,
    TOKENS,
)
from app.observability.tracing import set_attributes, span
from app.prompts.render import RenderError, render
from app.prompts.resolver import PromptResolver, ResolvedPrompt
from app.providers.errors import ProviderError
from app.providers.schemas import (
    Capability,
    ChatRequest,
    FinishReason,
    StreamAccumulator,
    StreamDelta,
    Usage,
)
from app.rate_limiting.limiter import Admission
from app.reliability.executor import (
    AttemptRecord,
    ExecutionFailedError,
    ReliableExecutor,
    StreamStart,
)
from app.reliability.retry import RetryPolicy
from app.routing.policies import PolicyStore
from app.routing.router import Router
from app.routing.types import Candidate, RoutingConstraints, RoutingDecision, RoutingRequest
from app.tenants.principals import ApiKeyPrincipal
from app.tenants.rbac import ApiKeyScope

log = get_logger("modelmesh.gateway")
ENDPOINT = "chat.completions"
ROUTE_HEADER_MAX = 256


RequestSource = Literal["gateway", "evaluation", "prompt_test"]


@dataclass(frozen=True, slots=True)
class GatewayContext:
    principal: ApiKeyPrincipal
    request_id: uuid.UUID
    client_request_id: str | None = None
    idempotency_key: str | None = None
    # Internal callers (evaluation, prompt tests) skip rate limits and the response cache: their
    # concurrency is bounded by their own configuration and they must observe the real model.
    # Budgets, routing, reliability and accounting apply to every source.
    source: RequestSource = "gateway"


@dataclass(slots=True)
class GatewayResponse:
    body: dict[str, Any]
    headers: dict[str, str]
    status_code: int = 200


@dataclass(slots=True)
class GatewayStream:
    events: AsyncIterator[bytes]
    headers: dict[str, str]


@dataclass(slots=True)
class _Prepared:
    body: GatewayChatRequest
    ctx: GatewayContext
    canonical: ChatRequest
    est_input_tokens: int
    started: float
    entry: RequestLogEntry
    verbose_route: bool
    decision: RoutingDecision | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    limits: Admission | None = None
    budget: BudgetSession | None = None
    cache: CacheLookup | None = None
    settled: bool = False
    prompt: ResolvedPrompt | None = None
    assignment: Assignment | None = None
    payload_policy: PayloadPolicy = field(default_factory=PayloadPolicy)
    response_content: str | None = None
    response_finish: str | None = None


def required_capabilities(body: GatewayChatRequest, canonical: ChatRequest) -> frozenset[str]:
    caps = {Capability.CHAT.value}
    if body.stream:
        caps.add(Capability.STREAMING.value)
    if canonical.response_format is not None:
        if canonical.response_format.type == "json_object":
            caps.add(Capability.JSON_MODE.value)
        elif canonical.response_format.type == "json_schema":
            caps.add(Capability.JSON_SCHEMA.value)
    if any(m.has_images() for m in canonical.messages):
        caps.add(Capability.VISION.value)
    return frozenset(caps)


def settle_usage(reported: Usage | None, canonical: ChatRequest, content: str) -> Usage:
    if reported is not None:
        return reported
    return Usage(
        input_tokens=estimate_input_tokens(canonical),
        output_tokens=estimate_text_tokens(content),
        source="estimated",
    )


def cost_of(model: ModelEntry, usage: Usage) -> Decimal | None:
    if model.price is None:
        return None
    return compute_cost(
        model.price,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        cache_write_tokens=usage.cache_write_tokens,
    )


def _route_header(decision: RoutingDecision) -> str:
    value = f"{decision.strategy}; {decision.explanation}".encode("ascii", "replace").decode()
    return value if len(value) <= ROUTE_HEADER_MAX else value[: ROUTE_HEADER_MAX - 1] + "~"


def _provider_time_s(attempts: list[AttemptRecord]) -> float:
    return sum(((a.latency_ms or 0) + (a.retry_delay_ms or 0)) for a in attempts) / 1000


class ChatCompletionService:
    def __init__(
        self,
        *,
        settings: Settings,
        catalog: CatalogCache,
        policies: PolicyStore,
        router: Router,
        executor: ReliableExecutor,
        request_log: RequestLogWriter,
        idempotency: IdempotencyStore,
        admission: AdmissionControl,
        cache: ResponseCache | None = None,
        prompts: PromptResolver | None = None,
        experiments: ExperimentAssigner | None = None,
        payloads: PayloadPolicyStore | None = None,
    ) -> None:
        self._settings = settings
        self._catalog = catalog
        self._policies = policies
        self._router = router
        self._executor = executor
        self._request_log = request_log
        self._idempotency = idempotency
        self._admission = admission
        self._cache = cache
        self._prompts = prompts
        self._experiments = experiments
        self._payloads = payloads

    @property
    def request_log(self) -> RequestLogWriter:
        return self._request_log

    # --- shared preparation ---------------------------------------------------------------

    async def _resolve(
        self, body: GatewayChatRequest, ctx: GatewayContext
    ) -> tuple[GatewayChatRequest, str, ResolvedPrompt | None, Assignment | None]:
        """Applies ``modelmesh.prompt`` and experiment assignment. Returns the effective body
        (rendered messages, prompt defaults, variant model), the model the client asked for, the
        prompt version used and the experiment assignment."""
        p = ctx.principal
        ref = body.options.prompt
        prompt: ResolvedPrompt | None = None
        if ref is not None:
            if self._prompts is None:
                raise InvalidRequestError("Prompt management is not enabled.", param="modelmesh")
            prompt = await self._prompts.resolve(
                p.organization_id,
                p.project_id,
                ref,
                allow_unpublished=ctx.source != "gateway",
            )
        requested = body.model or (prompt.default_model if prompt is not None else None)
        if requested is None:
            raise InvalidRequestError(
                "model is required: the prompt version has no default model.", param="model"
            )

        assignment: Assignment | None = None
        if ctx.source == "gateway" and self._experiments is not None:
            assignment = await self._experiments.assign(
                p,
                requested_model=requested,
                prompt_name=ref.name if ref is not None else None,
                end_user=body.user,
                request_id=ctx.request_id,
            )
        model = requested
        if assignment is not None:
            v = assignment.variant
            if v.prompt_version_id is not None and ref is not None and self._prompts is not None:
                prompt = await self._prompts.by_id(
                    p.organization_id, p.project_id, v.prompt_version_id
                )
            model = v.model or model

        update: dict[str, Any] = {"model": model}
        if prompt is not None:
            assert ref is not None
            try:
                rendered = render(prompt.template, prompt.variables, ref.variables)
            except RenderError as exc:
                raise InvalidRequestError(
                    f"Prompt '{prompt.name}' version {prompt.version}: {exc}",
                    code="prompt_render_failed",
                    param=exc.param,
                ) from exc
            update["messages"] = [*rendered, *body.messages]
            update.update(_prompt_defaults(body, prompt.default_params))
        return body.model_copy(update=update), requested, prompt, assignment

    async def _begin(self, body: GatewayChatRequest, ctx: GatewayContext) -> _Prepared:
        p = ctx.principal
        options = body.options
        if options.debug and not p.has_scope(ApiKeyScope.DEBUG):
            raise PermissionDeniedError(
                "modelmesh.debug requires an API key with the 'debug' scope.",
                code="scope_missing",
            )
        # Identifiers only: end_user and metadata are client-supplied and may be personal data.
        set_attributes(
            modelmesh__request_id=str(ctx.request_id),
            modelmesh__organization_id=str(p.organization_id),
            modelmesh__project_id=str(p.project_id),
            modelmesh__source=ctx.source,
            modelmesh__stream=body.stream,
        )
        effective, requested, prompt, assignment = await self._resolve(body, ctx)
        canonical = effective.to_canonical()
        payload_policy = (
            await self._payloads.get(p.organization_id, p.project_id)
            if self._payloads is not None and ctx.source == "gateway"
            else PayloadPolicy()
        )
        set_attributes(
            modelmesh__requested_model=requested,
            modelmesh__prompt_version_id=str(prompt.version_id) if prompt is not None else None,
            modelmesh__experiment_id=str(assignment.experiment_id) if assignment else None,
        )
        return _Prepared(
            body=effective,
            ctx=ctx,
            canonical=canonical,
            est_input_tokens=estimate_input_tokens(canonical),
            started=time.monotonic(),
            verbose_route=options.debug,
            prompt=prompt,
            assignment=assignment,
            payload_policy=payload_policy,
            entry=RequestLogEntry(
                id=ctx.request_id,
                organization_id=p.organization_id,
                project_id=p.project_id,
                api_key_id=p.api_key_id,
                endpoint=ENDPOINT,
                requested_model=requested,
                stream=body.stream,
                source=ctx.source,
                client_request_id=ctx.client_request_id,
                end_user=body.user,
                metadata=dict(options.metadata or {}),
                prompt_version_id=prompt.version_id if prompt is not None else None,
                assignment=assignment,
            ),
        )

    async def _decide(
        self,
        body: GatewayChatRequest,
        canonical: ChatRequest,
        principal: ApiKeyPrincipal,
        seed: uuid.UUID,
    ) -> RoutingDecision:
        routing = body.options.routing
        catalog = await self._catalog.get()
        tenant = await self._policies.get(principal.organization_id, principal.project_id)
        return await self._router.route(
            RoutingRequest(
                requested_model=body.model_name,
                required_capabilities=required_capabilities(body, canonical),
                est_input_tokens=estimate_input_tokens(canonical),
                max_output_tokens=body.output_limit,
                seed=seed,
                client_strategy=routing.strategy if routing else None,
                client_constraints=RoutingConstraints(
                    max_cost_usd=routing.max_cost_usd, max_latency_ms=routing.max_latency_ms
                )
                if routing
                else RoutingConstraints(),
                client_fallback=routing.fallback if routing else None,
            ),
            catalog=catalog,
            policies=tenant.routing,
            access=tenant.access,
        )

    async def dry_route(
        self, body: GatewayChatRequest, principal: ApiKeyPrincipal
    ) -> RoutingDecision:
        """The routing decision for ``body`` without calling a provider or recording anything.
        Raises the same errors as a real request (unknown model, access denied, no candidate).
        A prompt reference is resolved and rendered first (unpublished versions allowed)."""
        ctx = GatewayContext(principal=principal, request_id=uuid.uuid4(), source="evaluation")
        effective, _, _, _ = await self._resolve(body, ctx)
        return await self._decide(effective, effective.to_canonical(), principal, ctx.request_id)

    async def _route(self, prep: _Prepared) -> RoutingDecision:
        with span("modelmesh.route") as current:
            decision = await self._decide(
                prep.body, prep.canonical, prep.ctx.principal, prep.ctx.request_id
            )
            set_attributes(
                current,
                modelmesh__routing__strategy=decision.strategy,
                modelmesh__routing__policy_scope=decision.policy.scope,
                modelmesh__routing__primary=decision.primary.model.ref,
                modelmesh__routing__candidates=len(decision.candidates),
                modelmesh__routing__rejected=len(decision.rejected),
            )
        ROUTING_DECISIONS.labels(
            strategy=decision.strategy, policy_scope=decision.policy.scope
        ).inc()
        for r in decision.rejected:
            ROUTING_REJECTIONS.labels(reason=r.reason).inc()
        prep.decision = decision
        prep.entry.routing_policy_id = decision.policy.id
        prep.entry.routing_decision = decision.to_dict(verbose=True)
        prep.retry = RetryPolicy.from_settings(self._settings).with_overrides(decision.policy.retry)
        return decision

    async def _admit_limits(self, prep: _Prepared) -> None:
        """Rate limits apply to every request, cache hits included. Runs after routing so the
        token pre-charge uses the chosen model's output cap (a hit settles it back to zero)."""
        assert prep.decision is not None
        with span("modelmesh.rate_limit"):
            prep.limits = await self._admission.admit_limits(
                prep.ctx.principal,
                end_user=prep.body.user,
                member=str(prep.ctx.request_id),
                tokens=prep.est_input_tokens + prep.decision.primary.max_output_tokens,
            )

    async def _open_budget(self, prep: _Prepared) -> None:
        """A budget session whose ``admit`` the executor calls per candidate. Only requests that
        will call a provider open one: a cache hit costs nothing and reserves nothing."""
        with span("modelmesh.budget.open"):
            prep.budget = await self._admission.budget_session(
                prep.ctx.principal,
                request_id=prep.ctx.request_id,
                est_input_tokens=prep.est_input_tokens,
                deadline_s=self._deadline(prep) - time.monotonic(),
            )

    # --- response cache -------------------------------------------------------------------

    async def _cache_lookup(self, prep: _Prepared) -> tuple[CachedResponse, Candidate] | None:
        if self._cache is None:
            return None
        assert prep.decision is not None
        with span("modelmesh.cache.lookup") as current:
            lookup = await self._cache.lookup(
                prep.body,
                prep.ctx.principal,
                prep.decision,
                prompt_version_id=prep.prompt.version_id if prep.prompt is not None else None,
            )
            set_attributes(
                current,
                modelmesh__cache__result=lookup.result,
                modelmesh__cache__similarity=lookup.similarity,
            )
        prep.cache = lookup
        e = prep.entry
        e.cache_result = lookup.result
        if lookup.hit is None:
            return None
        cand = next(c for c in prep.decision.candidates if c.model.id == lookup.hit.model_id)
        e.cache_similarity = lookup.similarity
        e.final_provider = cand.model.provider
        e.final_model_id = cand.model.id
        e.cost_usd = Decimal(0)
        return lookup.hit, cand

    async def _cache_store(
        self,
        prep: _Prepared,
        cand: Candidate,
        content: str,
        finish: FinishReason | None,
        usage: Usage,
    ) -> None:
        if self._cache is None or prep.cache is None or finish is None:
            return
        await self._cache.store(
            prep.cache,
            principal=prep.ctx.principal,
            requested_model=prep.body.model_name,
            model=cand.model,
            value=CachedResponse(
                content=content,
                finish_reason=finish.value,
                model_id=cand.model.id,
                model_ref=cand.model.ref,
                provider=cand.model.provider,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                source_request_id=prep.ctx.request_id,
            ),
        )

    def _cache_block(self, prep: _Prepared, hit: CachedResponse | None = None) -> dict[str, Any]:
        lookup = prep.cache
        if lookup is None or lookup.result is None:
            return {}
        block: dict[str, Any] = {"result": lookup.result}
        if hit is not None:
            block["similarity"] = round(lookup.similarity or 0.0, 4)
            block["source_request_id"] = str(hit.source_request_id)
        return {"cache": block}

    def _hit_modelmesh(
        self, prep: _Prepared, cand: Candidate, hit: CachedResponse
    ) -> dict[str, Any]:
        assert prep.decision is not None
        return {
            "request_id": str(prep.ctx.request_id),
            "provider": cand.model.provider,
            "attempts": 0,
            "fallback": False,
            "cost_usd": "0",
            "usage_source": None,
            "route": prep.decision.to_dict(verbose=prep.verbose_route),
            **self._cache_block(prep, hit),
            **self._context_block(prep),
        }

    def _hit_headers(self, prep: _Prepared, cand: Candidate) -> dict[str, str]:
        assert prep.decision is not None
        assert prep.cache is not None
        return {
            "X-ModelMesh-Provider": cand.model.provider,
            "X-ModelMesh-Model": cand.model.ref,
            "X-ModelMesh-Attempts": "0",
            "X-ModelMesh-Route": _route_header(prep.decision),
            "X-ModelMesh-Cache": str(prep.cache.result),
            **self._context_headers(prep),
        }

    def _execution_error(self, prep: _Prepared, exc: ExecutionFailedError) -> AppError:
        prep.entry.attempts = exc.attempts
        if exc.reason == "budget_exceeded" and prep.budget is not None and prep.budget.denied:
            b = prep.budget.denied[0].budget
            return BudgetExceededError(
                f"The {b.label} budget (limit {b.limit_usd.normalize()} USD per {b.period}) does "
                "not have enough left for this request's worst-case cost. Lowering max_tokens "
                "reduces the amount reserved per request."
            )
        return execution_error(exc)

    def _build(self, prep: _Prepared) -> Any:
        def build(cand: Candidate) -> ChatRequest:
            return prep.canonical.model_copy(
                update={"model": cand.model.provider_model_id, "max_tokens": cand.max_output_tokens}
            )

        return build

    def _modelmesh_block(
        self, prep: _Prepared, cand: Candidate, usage: Usage, cost: Decimal | None, attempts: int
    ) -> dict[str, Any]:
        assert prep.decision is not None
        return {
            "request_id": str(prep.ctx.request_id),
            "provider": cand.model.provider,
            "attempts": attempts,
            "fallback": cand is not prep.decision.primary,
            "cost_usd": str(cost) if cost is not None else None,
            "usage_source": usage.source,
            "route": prep.decision.to_dict(verbose=prep.verbose_route),
            **self._cache_block(prep),
            **self._context_block(prep),
        }

    @staticmethod
    def _context_block(prep: _Prepared) -> dict[str, Any]:
        block: dict[str, Any] = {}
        if prep.prompt is not None:
            block["prompt"] = {
                "name": prep.prompt.name,
                "version": prep.prompt.version,
                "version_id": str(prep.prompt.version_id),
            }
        if prep.assignment is not None:
            block["experiment"] = {
                "id": str(prep.assignment.experiment_id),
                "variant": prep.assignment.variant.name,
            }
        return block

    @staticmethod
    def _context_headers(prep: _Prepared) -> dict[str, str]:
        headers: dict[str, str] = {}
        if prep.prompt is not None:
            headers["X-ModelMesh-Prompt"] = f"{prep.prompt.name}@{prep.prompt.version}"
        if prep.assignment is not None:
            a = prep.assignment
            headers["X-ModelMesh-Experiment"] = f"{a.experiment_id}; variant={a.variant.name}"
        return headers

    def _headers(self, prep: _Prepared, cand: Candidate, attempts: int) -> dict[str, str]:
        assert prep.decision is not None
        headers = {
            "X-ModelMesh-Provider": cand.model.provider,
            "X-ModelMesh-Model": cand.model.ref,
            "X-ModelMesh-Attempts": str(attempts),
            "X-ModelMesh-Route": _route_header(prep.decision),
        }
        warning = prep.budget.warning_header() if prep.budget is not None else None
        if warning:
            headers["X-ModelMesh-Budget-Warning"] = warning
        if prep.entry.cache_result is not None:
            headers["X-ModelMesh-Cache"] = prep.entry.cache_result
        headers.update(self._context_headers(prep))
        return headers

    def _record_usage(self, prep: _Prepared, cand: Candidate, usage: Usage) -> Decimal | None:
        e = prep.entry
        cost = cost_of(cand.model, usage)
        attempt = next(
            (
                a
                for a in reversed(e.attempts)
                if a.candidate is cand and a.outcome != "skipped_budget"
            ),
            None,
        )
        e.usage.append(
            UsageRow(
                provider=cand.model.provider,
                model_id=cand.model.id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                usage_source=usage.source,
                cost_usd=cost,
                pricing_id=cand.model.price.pricing_id if cand.model.price else None,
                attempt_id=attempt.id if attempt is not None else None,
            )
        )
        e.final_provider = cand.model.provider
        e.final_model_id = cand.model.id
        e.input_tokens = usage.input_tokens
        e.output_tokens = usage.output_tokens
        e.cached_input_tokens = usage.cached_input_tokens
        e.usage_source = usage.source
        e.cost_usd = cost
        TOKENS.labels(provider=cand.model.provider, model=cand.model.ref, direction="input").inc(
            usage.input_tokens
        )
        TOKENS.labels(provider=cand.model.provider, model=cand.model.ref, direction="output").inc(
            usage.output_tokens
        )
        return cost

    def _add_billed_failures(self, prep: _Prepared) -> None:
        """Failed attempts the provider may still have billed (timeouts after sending, stream
        errors) get an estimated input-only usage row, so spend is not under-counted."""
        e = prep.entry
        recorded = {u.attempt_id for u in e.usage}
        for a in e.attempts:
            if a.outcome != "error" or not a.possibly_billed or a.id in recorded:
                continue
            usage = Usage(input_tokens=prep.est_input_tokens, output_tokens=0, source="estimated")
            model = a.candidate.model
            e.usage.append(
                UsageRow(
                    provider=model.provider,
                    model_id=model.id,
                    input_tokens=usage.input_tokens,
                    output_tokens=0,
                    usage_source="estimated",
                    cost_usd=cost_of(model, usage),
                    pricing_id=model.price.pricing_id if model.price else None,
                    attempt_id=a.id,
                )
            )

    async def _settle(self, prep: _Prepared) -> None:
        """Idempotent: each step below is safe to repeat, and ``settled`` is set only at the
        end so a cancellation part-way through is completed by the ``finally`` path."""
        if prep.settled:
            return
        e = prep.entry
        self._add_billed_failures(prep)
        costs = [u.cost_usd for u in e.usage if u.cost_usd is not None]
        if costs:
            e.cost_usd = sum(costs, Decimal(0))
        elif prep.cache is None or prep.cache.hit is None:
            e.cost_usd = None  # a cache hit keeps its known cost of 0
        if prep.limits is not None:
            tokens = sum(u.input_tokens + u.output_tokens for u in e.usage)
            await self._admission.limiter.settle(prep.limits, tokens)
        if prep.budget is not None:
            await prep.budget.finish(e.cost_usd)
            e.reservation = prep.budget.reservation
            if e.reservation is not None:
                for c in e.reservation.crossings:
                    BUDGET_THRESHOLD_CROSSINGS.labels(
                        scope=c.budget.scope_type,
                        period=c.budget.period,
                        threshold=str(c.threshold),
                    ).inc()
        for u in e.usage:
            if u.cost_usd and u.model_id is not None:
                COST_USD.labels(provider=u.provider, model=_model_ref(prep, u.model_id)).inc(
                    float(u.cost_usd)
                )
        prep.settled = True

    async def _finish(self, prep: _Prepared, *, error: AppError | None = None) -> None:
        e = prep.entry
        await self._settle(prep)
        total = time.monotonic() - prep.started
        e.latency_ms = int(total * 1000)
        overhead = max(0.0, total - _provider_time_s(e.attempts))
        e.gateway_overhead_ms = int(overhead * 1000)
        if error is not None:
            e.status = "error"
            e.http_status = error.status_code
            e.error_type = error.error_type
            e.error_code = error.code
        GATEWAY_OVERHEAD.observe(overhead)
        set_attributes(
            modelmesh__status=e.status,
            modelmesh__error_code=e.error_code,
            modelmesh__final_provider=e.final_provider,
            modelmesh__final_model_id=str(e.final_model_id) if e.final_model_id else None,
            modelmesh__cache_result=e.cache_result,
            modelmesh__fallback_used=e.fallback_used,
            modelmesh__attempts=len(e.attempts),
            modelmesh__input_tokens=e.input_tokens,
            modelmesh__output_tokens=e.output_tokens,
            modelmesh__cost_usd=float(e.cost_usd) if e.cost_usd is not None else None,
            modelmesh__gateway_overhead_ms=e.gateway_overhead_ms,
        )
        GATEWAY_REQUESTS.labels(
            endpoint=ENDPOINT, status=e.status, stream=str(e.stream).lower()
        ).inc()
        if prep.payload_policy.enabled:
            e.payload = build_record(
                prep.payload_policy,
                prep.body.model_dump(mode="json", exclude_none=True),
                content=prep.response_content,
                finish_reason=prep.response_finish,
                status=e.status,
            )
        await self._request_log.submit(e)

    # --- non-streaming --------------------------------------------------------------------

    async def complete(self, body: GatewayChatRequest, ctx: GatewayContext) -> GatewayResponse:
        prep = await self._begin(body, ctx)
        p = ctx.principal
        fp = fingerprint(body.model_dump(mode="json", exclude_none=True))
        if ctx.idempotency_key:
            stored = await self._idempotency.begin(p.organization_id, ctx.idempotency_key, fp)
            if stored is not None:
                return GatewayResponse(
                    stored.body,
                    {**stored.headers, "X-ModelMesh-Idempotent-Replay": "true"},
                    stored.status_code,
                )
        try:
            decision = await self._route(prep)
            if ctx.source == "gateway":
                await self._admit_limits(prep)
                cached = await self._cache_lookup(prep) if prep.assignment is None else None
                if cached is not None:
                    return await self._complete_from_cache(prep, fp, *cached)
            await self._open_budget(prep)
            assert prep.budget is not None
            try:
                result = await self._executor.complete(
                    decision,
                    self._build(prep),
                    deadline=self._deadline(prep),
                    retry=prep.retry,
                    admit=prep.budget.admit,
                )
            except ExecutionFailedError as exc:
                raise self._execution_error(prep, exc) from exc
        except AppError as err:
            if ctx.idempotency_key:
                await self._idempotency.release(p.organization_id, ctx.idempotency_key)
            await self._finish(prep, error=err)
            raise

        cand, resp = result.candidate, result.response
        prep.entry.attempts = result.attempts
        prep.entry.fallback_used = result.fallback_used
        usage = settle_usage(resp.usage, prep.canonical, resp.content)
        self._record_usage(prep, cand, usage)
        await self._settle(prep)
        cost = prep.entry.cost_usd
        attempts = sum(a.outcome in ("success", "error") for a in result.attempts)
        response = GatewayResponse(
            completion_body(
                completion_id=f"chatcmpl-{ctx.request_id.hex}",
                created=int(time.time()),
                model=cand.model.ref,
                content=resp.content,
                finish=resp.finish_reason,
                usage=usage,
                modelmesh=self._modelmesh_block(prep, cand, usage, cost, attempts),
            ),
            self._headers(prep, cand, attempts),
        )
        prep.response_content, prep.response_finish = resp.content, resp.finish_reason.value
        await self._finish(prep)
        await self._cache_store(prep, cand, resp.content, resp.finish_reason, usage)
        await self._idempotent_complete(prep, fp, response)
        return response

    async def _idempotent_complete(
        self, prep: _Prepared, fp: str, response: GatewayResponse
    ) -> None:
        if prep.ctx.idempotency_key:
            await self._idempotency.complete(
                prep.ctx.principal.organization_id,
                prep.ctx.idempotency_key,
                fp,
                StoredResponse(response.status_code, response.body, response.headers),
            )

    async def _complete_from_cache(
        self, prep: _Prepared, fp: str, hit: CachedResponse, cand: Candidate
    ) -> GatewayResponse:
        response = GatewayResponse(
            completion_body(
                completion_id=f"chatcmpl-{prep.ctx.request_id.hex}",
                created=int(time.time()),
                model=cand.model.ref,
                content=hit.content,
                finish=FinishReason(hit.finish_reason),
                usage=Usage(input_tokens=0, output_tokens=0),
                modelmesh=self._hit_modelmesh(prep, cand, hit),
            ),
            self._hit_headers(prep, cand),
        )
        prep.response_content, prep.response_finish = hit.content, hit.finish_reason
        await self._finish(prep)
        await self._idempotent_complete(prep, fp, response)
        return response

    def _deadline(self, prep: _Prepared) -> float:
        limit = (
            self._settings.stream_deadline_s
            if prep.body.stream
            else self._settings.request_deadline_s
        )
        return prep.started + limit

    # --- streaming ------------------------------------------------------------------------

    async def stream(self, body: GatewayChatRequest, ctx: GatewayContext) -> GatewayStream:
        """Everything up to the first provider event happens here, so routing and provider
        failures still produce a normal JSON error response with the right status code."""
        if ctx.idempotency_key:
            raise InvalidRequestError(
                "Idempotency-Key is not supported for streaming requests.",
                code="idempotency_not_supported",
            )
        prep = await self._begin(body, ctx)
        try:
            decision = await self._route(prep)
            await self._admit_limits(prep)
            # Experiment traffic always reaches the model: a cache hit would hide the variant's
            # latency and cost, which are what the experiment measures.
            cached = await self._cache_lookup(prep) if prep.assignment is None else None
            if cached is not None:
                return await self._stream_from_cache(prep, *cached)
            await self._open_budget(prep)
            assert prep.budget is not None
            try:
                start = await self._executor.start_stream(
                    decision,
                    self._build(prep),
                    deadline=self._deadline(prep),
                    retry=prep.retry,
                    admit=prep.budget.admit,
                )
            except ExecutionFailedError as exc:
                raise self._execution_error(prep, exc) from exc
        except AppError as err:
            await self._finish(prep, error=err)
            raise
        prep.entry.attempts = start.attempts
        prep.entry.fallback_used = start.fallback_used
        attempts = sum(a.outcome in ("success", "error") for a in start.attempts)
        prep.entry.ttft_ms = int((time.monotonic() - prep.started) * 1000)
        return GatewayStream(
            self._stream_events(prep, start, attempts),
            {**self._headers(prep, start.candidate, attempts), "Cache-Control": "no-cache"},
        )

    async def _stream_from_cache(
        self, prep: _Prepared, hit: CachedResponse, cand: Candidate
    ) -> GatewayStream:
        """Replay a cached answer as an SSE stream. The request is logged before the stream is
        returned: nothing about it depends on the client reading the body."""
        cid = f"chatcmpl-{prep.ctx.request_id.hex}"
        created = int(time.time())
        model = cand.model.ref

        def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
            return sse(
                chunk_body(
                    completion_id=cid, created=created, model=model, delta=delta, finish=finish
                )
            )

        frames = [
            chunk({"role": "assistant", "content": ""}),
            chunk({"content": hit.content}),
            chunk({}, finish_reason(FinishReason(hit.finish_reason))),
        ]
        if prep.body.stream_options and prep.body.stream_options.include_usage:
            final = chunk_body(completion_id=cid, created=created, model=model, delta={})
            final["choices"] = []
            final["usage"] = usage_body(Usage(input_tokens=0, output_tokens=0))
            final["modelmesh"] = self._hit_modelmesh(prep, cand, hit)
            frames.append(sse(final))
        frames.append(SSE_DONE)
        prep.entry.ttft_ms = int((time.monotonic() - prep.started) * 1000)
        prep.response_content, prep.response_finish = hit.content, hit.finish_reason
        await self._finish(prep)

        async def replay() -> AsyncIterator[bytes]:
            for frame in frames:
                yield frame

        return GatewayStream(
            replay(), {**self._hit_headers(prep, cand), "Cache-Control": "no-cache"}
        )

    async def _stream_events(
        self, prep: _Prepared, start: StreamStart, attempts: int
    ) -> AsyncIterator[bytes]:
        cand = start.candidate
        cid = f"chatcmpl-{prep.ctx.request_id.hex}"
        created = int(time.time())
        model = cand.model.ref
        include_usage = bool(prep.body.stream_options and prep.body.stream_options.include_usage)
        deadline = self._deadline(prep)
        acc = StreamAccumulator()
        provider_error: ProviderError | None = None
        app_error: AppError | None = None
        cancelled = False

        def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
            return sse(
                chunk_body(
                    completion_id=cid, created=created, model=model, delta=delta, finish=finish
                )
            )

        try:
            yield chunk({"role": "assistant", "content": ""})
            async for event in _with_heartbeat(
                start.first_event, start.events, self._settings.stream_heartbeat_s, deadline
            ):
                if event is None:
                    yield SSE_PING
                    continue
                acc.add(event)
                if isinstance(event, StreamDelta) and event.content:
                    yield chunk({"content": event.content})
            yield chunk({}, finish_reason(acc.finish_reason))
            usage = settle_usage(acc.usage, prep.canonical, acc.text)
            self._record_usage(prep, cand, usage)
            await self._settle(prep)
            await self._cache_store(prep, cand, acc.text, acc.finish_reason, usage)
            cost = prep.entry.cost_usd
            if include_usage:
                final = chunk_body(completion_id=cid, created=created, model=model, delta={})
                final["choices"] = []
                final["usage"] = usage_body(usage)
                final["modelmesh"] = self._modelmesh_block(prep, cand, usage, cost, attempts)
                yield sse(final)
            yield SSE_DONE
        except ProviderError as exc:
            provider_error = exc
            app_error = execution_error(ExecutionFailedError("all_failed", start.attempts, exc))
            yield sse(_error_event(app_error, prep.ctx.request_id))
        except _DeadlineError:
            app_error = GatewayTimeoutError(
                "The stream exceeded its deadline.", code="deadline_exceeded"
            )
            yield sse(_error_event(app_error, prep.ctx.request_id))
        except (asyncio.CancelledError, GeneratorExit):
            cancelled = True
            raise
        finally:
            # The client may have disconnected (cancellation); finish bookkeeping regardless.
            with anyio.CancelScope(shield=True):
                await _aclose(start.events)
                total = time.monotonic() - start.started_monotonic
                await self._executor.finish_stream(
                    start, error=provider_error, total_latency_s=total
                )
                if acc.text and prep.entry.output_tokens is None:
                    usage = settle_usage(acc.usage, prep.canonical, acc.text)
                    self._record_usage(prep, cand, usage)
                if cancelled:
                    prep.entry.status = "cancelled"
                    prep.entry.http_status = 499
                if acc.text:
                    prep.response_content = acc.text
                    prep.response_finish = acc.finish_reason.value if acc.finish_reason else None
                await self._finish(prep, error=app_error)


def _prompt_defaults(body: GatewayChatRequest, defaults: GenerationParams) -> dict[str, Any]:
    """The prompt version's default parameters for every one the request leaves unset."""
    out: dict[str, Any] = {}
    for name in GenerationParams.model_fields:
        value = getattr(defaults, name)
        if value is None or getattr(body, name) is not None:
            continue
        if name == "max_tokens" and body.max_completion_tokens is not None:
            continue
        out[name] = value
    return out


def _model_ref(prep: _Prepared, model_id: uuid.UUID) -> str:
    for a in prep.entry.attempts:
        if a.candidate.model.id == model_id:
            return a.candidate.model.ref
    return str(model_id)


class _DeadlineError(Exception):
    pass


def _error_event(err: AppError, request_id: uuid.UUID) -> dict[str, Any]:
    return {
        "error": {
            "message": err.message,
            "type": err.error_type,
            "code": err.code,
            "param": None,
            "request_id": str(request_id),
        }
    }


async def _with_heartbeat[T](
    first: T, rest: AsyncIterator[T], interval_s: float, deadline: float
) -> AsyncIterator[T | None]:
    """Yield ``first`` then the rest of the stream; yield ``None`` whenever ``interval_s``
    passes without an event (the caller sends an SSE comment so proxies keep the connection
    open). Raises ``_DeadlineError`` once the monotonic ``deadline`` passes."""
    yield first
    pending: asyncio.Future[T] | None = None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _DeadlineError
            if pending is None:
                pending = asyncio.ensure_future(anext(rest))
            done, _ = await asyncio.wait({pending}, timeout=min(interval_s, remaining))
            if not done:
                if time.monotonic() >= deadline:
                    raise _DeadlineError
                yield None
                continue
            task, pending = pending, None
            try:
                value = task.result()
            except StopAsyncIteration:
                return
            yield value
    finally:
        if pending is not None:
            pending.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration, ProviderError):
                await pending


async def _aclose(events: AsyncIterator[Any]) -> None:
    aclose = getattr(events, "aclose", None)
    if aclose is not None:
        with suppress(Exception):
            await aclose()

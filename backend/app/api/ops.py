"""Liveness, readiness and metrics endpoints."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.database import tenant_scope
from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS, render_latest

router = APIRouter(tags=["ops"])
log = get_logger(__name__)
_CHECK_TIMEOUT_S = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up. Touches no dependencies."""
    return {"status": "ok"}


async def readiness(state: Any) -> tuple[str, dict[str, Any]]:
    """Dependency checks shared by ``/ready`` and the admin system-health view.

    Returns ``(status, checks)`` where status is ``ready``, ``degraded`` (Redis down: the gateway
    serves with documented fallbacks) or ``not_ready`` (Postgres down or schema behind).
    """
    checks: dict[str, Any] = {}

    try:
        await asyncio.wait_for(state.db.ping(), _CHECK_TIMEOUT_S)
        revision = await asyncio.wait_for(state.db.current_revision(), _CHECK_TIMEOUT_S)
        expected = state.expected_revision
        checks["database"] = {"status": "ok"}
        checks["migrations"] = {
            "status": "ok" if revision == expected else "behind",
            "current": revision,
            "expected": expected,
        }
        if tenant_scope.is_enabled():
            usable = await asyncio.wait_for(state.db.tenant_role_usable(), _CHECK_TIMEOUT_S)
            checks["tenant_rls"] = {"status": "ok" if usable else "error"}
        else:
            checks["tenant_rls"] = {"status": "disabled"}
    except Exception as exc:
        DEPENDENCY_ERRORS.labels("postgres", "ready").inc()
        log.warning("ready_check_failed", dependency="postgres", error=type(exc).__name__)
        checks["database"] = {"status": "error", "error": type(exc).__name__}

    try:
        await asyncio.wait_for(state.redis.ping(), _CHECK_TIMEOUT_S)
        checks["redis"] = {"status": "ok"}
    except Exception as exc:
        DEPENDENCY_ERRORS.labels("redis", "ready").inc()
        log.warning("ready_check_failed", dependency="redis", error=type(exc).__name__)
        checks["redis"] = {"status": "error", "error": type(exc).__name__}

    # Configuration only: provider reachability is tracked by circuit breakers, not probed here.
    checks["providers"] = {"status": "ok", "configured": state.providers.names()}
    # Informational: without a ready embedder the semantic cache is bypassed, never an outage.
    checks["semantic_cache"] = {"status": "ok", "embedder": state.gateway.cache.embedder_state()}

    db_ok = (
        checks["database"]["status"] == "ok"
        and checks.get("migrations", {}).get("status") == "ok"
        # RLS enabled but unusable would fail every organization-scoped request.
        and checks.get("tenant_rls", {}).get("status") != "error"
    )
    if not db_ok:
        return "not_ready", checks
    if checks["redis"]["status"] != "ok":
        return "degraded", checks
    return "ready", checks


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness: Postgres reachable and migrated, Redis reachable (see ``readiness``)."""
    status, checks = await readiness(request.app.state)
    code = 503 if status == "not_ready" else 200
    return JSONResponse({"status": status, "checks": checks}, status_code=code)


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    body, content_type = render_latest()
    return Response(content=body, media_type=content_type)

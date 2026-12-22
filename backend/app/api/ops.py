"""Liveness, readiness and metrics endpoints."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS, render_latest

router = APIRouter(tags=["ops"])
log = get_logger(__name__)
_CHECK_TIMEOUT_S = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up. Touches no dependencies."""
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness: Postgres reachable and migrated, Redis reachable.

    Redis down => ``degraded`` (200): the gateway can still serve with documented fallbacks.
    Postgres down or schema behind => ``not_ready`` (503).
    """
    state = request.app.state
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
        checks["database"]["status"] == "ok" and checks.get("migrations", {}).get("status") == "ok"
    )
    if not db_ok:
        status, code = "not_ready", 503
    elif checks["redis"]["status"] != "ok":
        status, code = "degraded", 200
    else:
        status, code = "ready", 200
    return JSONResponse({"status": status, "checks": checks}, status_code=code)


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    body, content_type = render_latest()
    return Response(content=body, media_type=content_type)

"""``GET /v1/models``: models and aliases the calling key's project may use."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter

from app.api.deps import require_scope
from app.api.gateway.deps import GatewayDep
from app.tenants.principals import ApiKeyPrincipal
from app.tenants.rbac import ApiKeyScope

router = APIRouter()


@router.get("/models")
async def list_models(
    gateway: GatewayDep,
    principal: Annotated[ApiKeyPrincipal, require_scope(ApiKeyScope.MODELS_READ)],
) -> dict[str, Any]:
    catalog = await gateway.catalog.get()
    tenant = await gateway.policies.get(principal.organization_id, principal.project_id)
    data: list[dict[str, Any]] = [
        {
            "id": m.ref,
            "object": "model",
            "owned_by": m.provider,
            "modelmesh": {
                "type": "model",
                "capabilities": sorted(m.capabilities),
                "context_window": m.context_window,
                "max_output_tokens": m.max_output_tokens,
            },
        }
        for m in catalog.models
        if m.active and gateway.providers.has(m.provider) and tenant.access.permits(m)
    ]
    data += [
        {
            "id": name,
            "object": "model",
            "owned_by": "modelmesh",
            "modelmesh": {"type": "alias", "strategy": p.strategy, "scope": p.scope},
        }
        for name, p in sorted(tenant.routing.items())
    ]
    return {"object": "list", "data": data}

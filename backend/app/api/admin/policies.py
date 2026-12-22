"""Access policies and routing policies (tenant scope), plus platform default policies."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Response, status

from app.api.deps import OrgAccessDep, PlatformAdmin, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.billing.tokens import estimate_input_tokens
from app.catalog.snapshot import load_snapshot
from app.core.errors import InvalidRequestError
from app.gateway.service import required_capabilities
from app.routing.admin import PolicyAdminService
from app.routing.policies import load_tenant_policies
from app.routing.schemas import (
    AccessPolicyIn,
    AccessPolicyOut,
    RoutingPolicyIn,
    RoutingPolicyOut,
    SimulateIn,
)
from app.routing.types import RoutingConstraints, RoutingRequest
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(prefix="/orgs/{org_id}", tags=["admin: policies"])
platform_router = APIRouter(prefix="/routing-policies", tags=["admin: platform policies"])

Admin = Annotated[OrgAccess, require_org_role(Role.ADMIN)]
Developer = Annotated[OrgAccess, require_org_role(Role.DEVELOPER)]


# --- access policies -----------------------------------------------------------------------


@router.get("/access-policy", response_model=AccessPolicyOut)
async def get_org_access_policy(access: OrgAccessDep, session: SessionDep) -> AccessPolicyOut:
    return await PolicyAdminService(session).get_access(access, None)


@router.put("/access-policy", response_model=AccessPolicyOut)
async def put_org_access_policy(
    body: AccessPolicyIn, access: Admin, session: SessionDep, gateway: GatewayDep
) -> AccessPolicyOut:
    out = await PolicyAdminService(session).put_access(access, None, body)
    gateway.policies.invalidate(access.organization_id)
    return out


@router.get("/projects/{project_id}/access-policy", response_model=AccessPolicyOut)
async def get_project_access_policy(
    project_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> AccessPolicyOut:
    return await PolicyAdminService(session).get_access(access, project_id)


@router.put("/projects/{project_id}/access-policy", response_model=AccessPolicyOut)
async def put_project_access_policy(
    project_id: uuid.UUID,
    body: AccessPolicyIn,
    access: Admin,
    session: SessionDep,
    gateway: GatewayDep,
) -> AccessPolicyOut:
    out = await PolicyAdminService(session).put_access(access, project_id, body)
    gateway.policies.invalidate(access.organization_id)
    return out


# --- tenant routing policies ---------------------------------------------------------------


@router.get("/routing-policies", response_model=list[RoutingPolicyOut])
async def list_routing_policies(
    access: OrgAccessDep, session: SessionDep
) -> list[RoutingPolicyOut]:
    rows = await PolicyAdminService(session).list_routing(access.organization_id)
    return [RoutingPolicyOut.model_validate(r) for r in rows]


@router.post(
    "/routing-policies", response_model=RoutingPolicyOut, status_code=status.HTTP_201_CREATED
)
async def create_routing_policy(
    body: RoutingPolicyIn, access: Admin, session: SessionDep, gateway: GatewayDep
) -> RoutingPolicyOut:
    service = PolicyAdminService(session)
    await service.check_project(access, body.project_id)
    row = await service.create_routing(access.actor, access.organization_id, body)
    gateway.policies.invalidate(access.organization_id)
    return RoutingPolicyOut.model_validate(row)


@router.get("/routing-policies/{policy_id}", response_model=RoutingPolicyOut)
async def get_routing_policy(
    policy_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> RoutingPolicyOut:
    row = await PolicyAdminService(session).get_routing(access.organization_id, policy_id)
    return RoutingPolicyOut.model_validate(row)


@router.put("/routing-policies/{policy_id}", response_model=RoutingPolicyOut)
async def update_routing_policy(
    policy_id: uuid.UUID,
    body: RoutingPolicyIn,
    access: Admin,
    session: SessionDep,
    gateway: GatewayDep,
) -> RoutingPolicyOut:
    service = PolicyAdminService(session)
    await service.check_project(access, body.project_id)
    row = await service.update_routing(access.actor, access.organization_id, policy_id, body)
    gateway.policies.invalidate(access.organization_id)
    return RoutingPolicyOut.model_validate(row)


@router.delete("/routing-policies/{policy_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_routing_policy(
    policy_id: uuid.UUID, access: Admin, session: SessionDep, gateway: GatewayDep
) -> Response:
    await PolicyAdminService(session).delete_routing(
        access.actor, access.organization_id, policy_id
    )
    gateway.policies.invalidate(access.organization_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/routing/simulate")
async def simulate_routing(
    body: SimulateIn, access: Developer, session: SessionDep, gateway: GatewayDep
) -> dict[str, Any]:
    """Return the routing decision for a sample request without calling any provider."""
    await PolicyAdminService(session).check_project(access, body.project_id)
    req = body.request
    if req.model is None:
        raise InvalidRequestError(
            "Routing simulation needs an explicit model.", param="request.model"
        )
    canonical = req.to_canonical()
    routing = req.options.routing
    tenant = await load_tenant_policies(session, access.organization_id, body.project_id)
    decision = await gateway.router.route(
        RoutingRequest(
            requested_model=req.model_name,
            required_capabilities=required_capabilities(req, canonical),
            est_input_tokens=estimate_input_tokens(canonical),
            max_output_tokens=req.output_limit,
            seed=uuid.uuid4(),
            client_strategy=routing.strategy if routing else None,
            client_constraints=RoutingConstraints(
                max_cost_usd=routing.max_cost_usd, max_latency_ms=routing.max_latency_ms
            )
            if routing
            else RoutingConstraints(),
            client_fallback=routing.fallback if routing else None,
        ),
        catalog=await load_snapshot(session),
        policies=tenant.routing,
        access=tenant.access,
    )
    return {"decision": decision.to_dict(verbose=True)}


# --- platform routing policies (defaults for every tenant) ---------------------------------


@platform_router.get("", response_model=list[RoutingPolicyOut])
async def list_platform_policies(
    admin: PlatformAdmin, session: SessionDep
) -> list[RoutingPolicyOut]:
    rows = await PolicyAdminService(session).list_routing(None)
    return [RoutingPolicyOut.model_validate(r) for r in rows]


@platform_router.post("", response_model=RoutingPolicyOut, status_code=status.HTTP_201_CREATED)
async def create_platform_policy(
    body: RoutingPolicyIn, admin: PlatformAdmin, session: SessionDep, gateway: GatewayDep
) -> RoutingPolicyOut:
    row = await PolicyAdminService(session).create_routing(admin.actor, None, body)
    gateway.policies.invalidate()
    return RoutingPolicyOut.model_validate(row)


@platform_router.put("/{policy_id}", response_model=RoutingPolicyOut)
async def update_platform_policy(
    policy_id: uuid.UUID,
    body: RoutingPolicyIn,
    admin: PlatformAdmin,
    session: SessionDep,
    gateway: GatewayDep,
) -> RoutingPolicyOut:
    row = await PolicyAdminService(session).update_routing(admin.actor, None, policy_id, body)
    gateway.policies.invalidate()
    return RoutingPolicyOut.model_validate(row)


@platform_router.delete("/{policy_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_platform_policy(
    policy_id: uuid.UUID, admin: PlatformAdmin, session: SessionDep, gateway: GatewayDep
) -> Response:
    await PolicyAdminService(session).delete_routing(admin.actor, None, policy_id)
    gateway.policies.invalidate()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

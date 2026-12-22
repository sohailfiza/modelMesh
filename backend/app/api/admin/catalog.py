"""Global provider/model registry and pricing. Reads: any signed-in user. Writes: platform admin."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import CurrentUser, PlatformAdmin, SessionDep
from app.api.gateway.deps import GatewayDep
from app.billing.recalculate import recalculate_costs
from app.catalog.schemas import (
    ModelCreate,
    ModelOut,
    ModelUpdate,
    PricingIn,
    PricingOut,
    ProviderOut,
    ProviderUpdate,
)
from app.catalog.service import CatalogService

router = APIRouter(tags=["admin: catalog"])


@router.get("/providers", response_model=list[ProviderOut])
async def list_providers(
    user: CurrentUser, session: SessionDep, gateway: GatewayDep
) -> list[ProviderOut]:
    return [
        ProviderOut.model_validate(p).model_copy(
            update={"configured": gateway.providers.has(p.slug)}
        )
        for p in await CatalogService(session).list_providers()
    ]


@router.patch("/providers/{provider_id}", response_model=ProviderOut)
async def update_provider(
    provider_id: uuid.UUID,
    body: ProviderUpdate,
    admin: PlatformAdmin,
    session: SessionDep,
    gateway: GatewayDep,
) -> ProviderOut:
    provider = await CatalogService(session).update_provider(admin.actor, provider_id, body)
    gateway.invalidate_caches()
    return ProviderOut.model_validate(provider).model_copy(
        update={"configured": gateway.providers.has(provider.slug)}
    )


@router.get("/models", response_model=list[ModelOut])
async def list_models(user: CurrentUser, session: SessionDep) -> list[ModelOut]:
    return await CatalogService(session).list_models()


@router.post("/models", response_model=ModelOut, status_code=status.HTTP_201_CREATED)
async def create_model(
    body: ModelCreate, admin: PlatformAdmin, session: SessionDep, gateway: GatewayDep
) -> ModelOut:
    model = await CatalogService(session).create_model(admin.actor, body)
    gateway.invalidate_caches()
    return model


@router.get("/models/{model_id}", response_model=ModelOut)
async def get_model(model_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> ModelOut:
    return await CatalogService(session).get_model(model_id)


@router.patch("/models/{model_id}", response_model=ModelOut)
async def update_model(
    model_id: uuid.UUID,
    body: ModelUpdate,
    admin: PlatformAdmin,
    session: SessionDep,
    gateway: GatewayDep,
) -> ModelOut:
    model = await CatalogService(session).update_model(admin.actor, model_id, body)
    gateway.invalidate_caches()
    return model


@router.get("/models/{model_id}/pricing", response_model=list[PricingOut])
async def pricing_history(
    model_id: uuid.UUID, user: CurrentUser, session: SessionDep
) -> list[PricingOut]:
    return [
        PricingOut.model_validate(p)
        for p in await CatalogService(session).pricing_history(model_id)
    ]


@router.post(
    "/models/{model_id}/pricing", response_model=PricingOut, status_code=status.HTTP_201_CREATED
)
async def add_price(
    model_id: uuid.UUID,
    body: PricingIn,
    admin: PlatformAdmin,
    session: SessionDep,
    gateway: GatewayDep,
) -> PricingOut:
    price = await CatalogService(session).add_price(admin.actor, model_id, body)
    gateway.invalidate_caches()
    return PricingOut.model_validate(price)


class RecalculateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    model_id: uuid.UUID
    pricing_id: uuid.UUID
    start: datetime = Field(alias="from")
    end: datetime = Field(alias="to")


@router.post("/pricing/recalculate")
async def recalculate_pricing(
    body: RecalculateIn, admin: PlatformAdmin, session: SessionDep
) -> dict[str, Any]:
    """Recompute stored usage costs for one model over a window with a chosen price version."""
    return await recalculate_costs(
        session,
        admin.actor,
        model_id=body.model_id,
        pricing_id=body.pricing_id,
        start=body.start,
        end=body.end,
    )

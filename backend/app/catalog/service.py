"""Platform-admin management of providers, models and versioned prices."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import Actor, record_audit
from app.catalog.schemas import (
    ModelCreate,
    ModelOut,
    ModelUpdate,
    PricingIn,
    PricingOut,
    ProviderUpdate,
)
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError
from app.core.time import utcnow
from app.database.models import LLMModel, ModelPricing, Provider


class CatalogService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- providers ------------------------------------------------------------------------

    async def list_providers(self) -> list[Provider]:
        return list(await self.session.scalars(select(Provider).order_by(Provider.slug)))

    async def update_provider(
        self, actor: Actor, provider_id: uuid.UUID, body: ProviderUpdate
    ) -> Provider:
        provider = await self.session.get(Provider, provider_id)
        if provider is None:
            raise NotFoundError("Provider not found.")
        changes = body.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(provider, field, value)
        record_audit(
            self.session,
            actor=actor,
            action="provider.update",
            organization_id=None,
            target_type="provider",
            target_id=provider.id,
            changes=changes,
        )
        await self.session.commit()
        await self.session.refresh(provider)
        return provider

    # --- models ---------------------------------------------------------------------------

    async def _model_out(self, model: LLMModel, provider_slug: str | None = None) -> ModelOut:
        if provider_slug is None:
            provider = await self.session.get(Provider, model.provider_id)
            assert provider is not None
            provider_slug = provider.slug
        price = await self.session.scalar(
            select(ModelPricing).where(
                ModelPricing.model_id == model.id, ModelPricing.effective_to.is_(None)
            )
        )
        return ModelOut(
            id=model.id,
            provider=provider_slug,
            name=model.name,
            ref=f"{provider_slug}/{model.name}",
            provider_model_id=model.provider_model_id,
            capabilities=sorted(model.capabilities),
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
            default_max_output_tokens=model.default_max_output_tokens,
            status=model.status,
            metadata=model.metadata_,
            pricing=PricingOut.model_validate(price) if price else None,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    async def list_models(self) -> list[ModelOut]:
        rows = (
            await self.session.execute(
                select(LLMModel, Provider.slug)
                .join(Provider, Provider.id == LLMModel.provider_id)
                .order_by(Provider.slug, LLMModel.name)
            )
        ).all()
        return [await self._model_out(m, slug) for m, slug in rows]

    async def get_model(self, model_id: uuid.UUID) -> ModelOut:
        model = await self.session.get(LLMModel, model_id)
        if model is None:
            raise NotFoundError("Model not found.")
        return await self._model_out(model)

    async def create_model(self, actor: Actor, body: ModelCreate) -> ModelOut:
        provider = await self.session.scalar(select(Provider).where(Provider.slug == body.provider))
        if provider is None:
            raise InvalidRequestError(f"Unknown provider '{body.provider}'.", param="provider")
        model = LLMModel(
            provider_id=provider.id,
            name=body.name,
            provider_model_id=body.provider_model_id,
            capabilities=sorted(set(body.capabilities)),
            context_window=body.context_window,
            max_output_tokens=body.max_output_tokens,
            default_max_output_tokens=body.default_max_output_tokens
            or min(body.max_output_tokens, 4096),
            metadata_=body.metadata,
        )
        self.session.add(model)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_models_provider_id_name"):
                raise ConflictError(
                    f"Model '{body.provider}/{body.name}' already exists.", code="model_exists"
                ) from exc
            raise
        if body.pricing is not None:
            self._add_price(model.id, 1, body.pricing, actor)
        record_audit(
            self.session,
            actor=actor,
            action="model.create",
            organization_id=None,
            target_type="model",
            target_id=model.id,
            changes={"ref": f"{provider.slug}/{model.name}"},
        )
        await self.session.commit()
        return await self._model_out(model, provider.slug)

    async def update_model(self, actor: Actor, model_id: uuid.UUID, body: ModelUpdate) -> ModelOut:
        model = await self.session.get(LLMModel, model_id)
        if model is None:
            raise NotFoundError("Model not found.")
        changes: dict[str, Any] = body.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(model, "metadata_" if field == "metadata" else field, value)
        if not (
            0 < model.default_max_output_tokens <= model.max_output_tokens <= model.context_window
        ):
            await self.session.rollback()
            raise InvalidRequestError(
                "Token limits must satisfy default_max_output_tokens <= max_output_tokens "
                "<= context_window."
            )
        record_audit(
            self.session,
            actor=actor,
            action="model.update",
            organization_id=None,
            target_type="model",
            target_id=model.id,
            changes=changes,
        )
        await self.session.commit()
        await self.session.refresh(model)  # updated_at is set by the database
        return await self._model_out(model)

    # --- pricing --------------------------------------------------------------------------

    async def pricing_history(self, model_id: uuid.UUID) -> list[ModelPricing]:
        if await self.session.get(LLMModel, model_id) is None:
            raise NotFoundError("Model not found.")
        return list(
            await self.session.scalars(
                select(ModelPricing)
                .where(ModelPricing.model_id == model_id)
                .order_by(ModelPricing.version.desc())
            )
        )

    def _add_price(
        self, model_id: uuid.UUID, version: int, body: PricingIn, actor: Actor
    ) -> ModelPricing:
        price = ModelPricing(
            model_id=model_id,
            version=version,
            input_per_mtok=body.input_per_mtok,
            output_per_mtok=body.output_per_mtok,
            cached_input_per_mtok=body.cached_input_per_mtok
            if body.cached_input_per_mtok is not None
            else body.input_per_mtok,
            cache_write_per_mtok=body.cache_write_per_mtok
            if body.cache_write_per_mtok is not None
            else body.input_per_mtok,
            effective_from=body.effective_from or utcnow(),
            source_url=body.source_url,
            as_of=body.as_of,
            notes=body.notes,
            created_by=actor.id if actor.type == "user" else None,
        )
        self.session.add(price)
        return price

    async def add_price(self, actor: Actor, model_id: uuid.UUID, body: PricingIn) -> ModelPricing:
        """Close the open price and insert the next version atomically.

        The model row is locked (``SELECT ... FOR UPDATE``) so concurrent price changes for the
        same model serialize; the partial unique index guarantees one open price regardless.
        """
        model = await self.session.scalar(
            select(LLMModel).where(LLMModel.id == model_id).with_for_update()
        )
        if model is None:
            raise NotFoundError("Model not found.")
        current = await self.session.scalar(
            select(ModelPricing).where(
                ModelPricing.model_id == model_id, ModelPricing.effective_to.is_(None)
            )
        )
        effective_from = body.effective_from or utcnow()
        if effective_from < utcnow() - timedelta(minutes=5):
            raise InvalidRequestError(
                "effective_from cannot be in the past; use pricing recalculation to correct "
                "historical costs.",
                param="effective_from",
            )
        version = 1
        if current is not None:
            if effective_from <= current.effective_from:
                raise InvalidRequestError(
                    "effective_from must be after the current price's effective_from.",
                    param="effective_from",
                )
            current.effective_to = effective_from
            version = current.version + 1
            await self.session.flush()
        price = self._add_price(
            model_id, version, body.model_copy(update={"effective_from": effective_from}), actor
        )
        record_audit(
            self.session,
            actor=actor,
            action="model.price.create",
            organization_id=None,
            target_type="model",
            target_id=model_id,
            changes={
                "version": version,
                "input_per_mtok": str(body.input_per_mtok),
                "output_per_mtok": str(body.output_per_mtok),
            },
        )
        await self.session.commit()
        return price

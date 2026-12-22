"""Idempotent seeding of the provider/model registry from ``default_catalog.json``.

Only missing rows are inserted. Existing providers, models and prices are never modified, so
admin edits survive re-running the sync (it runs on every ``docker compose up``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.database.models import LLMModel, ModelPricing, Provider

DEFAULT_CATALOG = Path(__file__).with_name("default_catalog.json")


@dataclass
class SyncResult:
    providers_added: int = 0
    models_added: int = 0
    prices_added: int = 0


def load_catalog_file(path: Path = DEFAULT_CATALOG) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


async def sync_catalog(session: AsyncSession, data: dict[str, Any] | None = None) -> SyncResult:
    data = data if data is not None else load_catalog_file()
    result = SyncResult()
    providers = {p.slug: p for p in (await session.scalars(select(Provider))).all()}
    for spec in data["providers"]:
        if spec["slug"] not in providers:
            provider = Provider(slug=spec["slug"], display_name=spec["display_name"])
            session.add(provider)
            providers[spec["slug"]] = provider
            result.providers_added += 1
    await session.flush()

    existing = {(m.provider_id, m.name): m for m in (await session.scalars(select(LLMModel))).all()}
    priced = set((await session.scalars(select(ModelPricing.model_id).distinct())).all())
    for spec in data["models"]:
        provider = providers[spec["provider"]]
        model = existing.get((provider.id, spec["name"]))
        if model is None:
            model = LLMModel(
                provider_id=provider.id,
                name=spec["name"],
                provider_model_id=spec["provider_model_id"],
                capabilities=spec["capabilities"],
                context_window=spec["context_window"],
                max_output_tokens=spec["max_output_tokens"],
                default_max_output_tokens=spec["default_max_output_tokens"],
                metadata_=spec.get("metadata", {}),
            )
            session.add(model)
            await session.flush()
            result.models_added += 1
        price = spec.get("pricing")
        if price and model.id not in priced:
            session.add(
                ModelPricing(
                    model_id=model.id,
                    version=1,
                    input_per_mtok=Decimal(price["input_per_mtok"]),
                    output_per_mtok=Decimal(price["output_per_mtok"]),
                    cached_input_per_mtok=Decimal(
                        price.get("cached_input_per_mtok", price["input_per_mtok"])
                    ),
                    cache_write_per_mtok=Decimal(
                        price.get("cache_write_per_mtok", price["input_per_mtok"])
                    ),
                    effective_from=utcnow(),
                    source_url=price.get("source_url"),
                    notes=price.get("notes"),
                )
            )
            result.prices_added += 1
    await session.commit()
    return result

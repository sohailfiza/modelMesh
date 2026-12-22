from __future__ import annotations

import uuid
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from app.billing.pricing import Price
from app.catalog.snapshot import CatalogSnapshot, ModelEntry
from app.routing.stats import ModelStats, ModelStatsStore
from app.routing.types import RoutingRequest


def model(
    ref: str,
    *,
    price: tuple[str, str] | None = ("1", "2"),
    caps: Iterable[str] = ("chat", "streaming"),
    context: int = 100_000,
    max_out: int = 8192,
    default_out: int = 1000,
    status: str = "active",
    provider_enabled: bool = True,
) -> ModelEntry:
    provider, name = ref.split("/")
    return ModelEntry(
        id=uuid.uuid5(uuid.NAMESPACE_URL, ref),
        provider=provider,
        name=name,
        provider_model_id=name,
        capabilities=frozenset(caps),
        context_window=context,
        max_output_tokens=max_out,
        default_max_output_tokens=default_out,
        status=status,
        provider_enabled=provider_enabled,
        price=Price(uuid.uuid4(), 1, Decimal(price[0]), Decimal(price[1]), Decimal(0), Decimal(0))
        if price
        else None,
    )


def catalog(*models: ModelEntry) -> CatalogSnapshot:
    return CatalogSnapshot(models)


def rreq(model: str = "auto", **kw: Any) -> RoutingRequest:
    base: dict[str, Any] = {
        "requested_model": model,
        "required_capabilities": frozenset({"chat"}),
        "est_input_tokens": 100,
        "max_output_tokens": None,
        "seed": uuid.UUID(int=1),
    }
    base.update(kw)
    return RoutingRequest(**base)


class FakeStats(ModelStatsStore):
    def __init__(self, stats: dict[str, ModelStats] | None = None) -> None:
        self.stats = stats or {}
        self.recorded: list[tuple[str, bool, float | None]] = []

    async def record(self, ref: str, *, ok: bool, latency_ms: float | None) -> None:
        self.recorded.append((ref, ok, latency_ms))

    async def get_many(self, refs: Iterable[str]) -> dict[str, ModelStats]:
        return {r: self.stats.get(r, ModelStats()) for r in refs}


class FakeBreaker:
    def __init__(self, open_keys: Iterable[str] = ()) -> None:
        self.open_keys = set(open_keys)

    async def is_open(self, key: str) -> bool:
        return key in self.open_keys

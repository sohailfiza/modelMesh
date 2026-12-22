"""Cost arithmetic. All money is ``Decimal`` USD; prices are per million tokens (LLD §6.1)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

_MTOK = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class Price:
    pricing_id: uuid.UUID
    version: int
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal
    cache_write_per_mtok: Decimal
    currency: str = "USD"


def compute_cost(
    price: Price,
    *,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> Decimal:
    """Cost of one call. ``input_tokens`` is the total prompt size (cached reads and writes
    included), so those are subtracted before the base input price is applied."""
    uncached = max(0, input_tokens - cached_input_tokens - cache_write_tokens)
    total = (
        uncached * price.input_per_mtok
        + cached_input_tokens * price.cached_input_per_mtok
        + cache_write_tokens * price.cache_write_per_mtok
        + output_tokens * price.output_per_mtok
    )
    return total / _MTOK


def estimate_max_cost(price: Price, *, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Upper-bound estimate used for routing filters and budget reservations: every input
    token at the uncached price and the full output allowance."""
    return compute_cost(price, input_tokens=input_tokens, output_tokens=max_output_tokens)

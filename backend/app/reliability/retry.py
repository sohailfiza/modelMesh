"""Retry policy: capped exponential backoff with full jitter, honoring Retry-After (LLD §5.1)."""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from typing import Any

from app.core.settings import Settings


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts_per_candidate: int = 2
    max_total_attempts: int = 4
    base_delay_s: float = 0.25
    max_delay_s: float = 4.0
    max_retry_after_s: float = 10.0

    @classmethod
    def from_settings(cls, settings: Settings) -> RetryPolicy:
        return cls(
            max_attempts_per_candidate=settings.retry_max_attempts_per_candidate,
            max_total_attempts=settings.retry_max_total_attempts,
            base_delay_s=settings.retry_base_delay_s,
            max_delay_s=settings.retry_max_delay_s,
            max_retry_after_s=settings.retry_max_retry_after_s,
        )

    def with_overrides(self, overrides: dict[str, Any]) -> RetryPolicy:
        """Routing policies may tune retries within the server-wide caps."""
        return replace(
            self,
            max_attempts_per_candidate=min(
                int(overrides.get("max_attempts_per_candidate", self.max_attempts_per_candidate)),
                5,
            ),
            max_total_attempts=min(
                int(overrides.get("max_total_attempts", self.max_total_attempts)),
                self.max_total_attempts,
            ),
            base_delay_s=float(overrides.get("base_delay_s", self.base_delay_s)),
            max_delay_s=min(float(overrides.get("max_delay_s", self.max_delay_s)), 30.0),
        )

    def delay(self, attempt: int, retry_after_s: float | None, rng: random.Random) -> float | None:
        """Delay before retry number ``attempt`` (1-based), or None to stop retrying this
        candidate (the provider asked us to wait longer than we are willing to)."""
        if retry_after_s is not None and retry_after_s > self.max_retry_after_s:
            return None
        cap = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        jittered = rng.uniform(0, cap)
        return max(retry_after_s or 0.0, jittered)

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.database.models.policies import STRATEGIES
from app.gateway.schemas import GatewayChatRequest

ModelRef = Annotated[
    str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
]
Strategy = Literal[STRATEGIES]  # type: ignore[valid-type]
PolicyName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]


class AccessPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_providers: list[str] | None = None
    denied_providers: list[str] = Field(default_factory=list)
    allowed_models: list[ModelRef] | None = None
    denied_models: list[ModelRef] = Field(default_factory=list)
    allow_cross_provider_fallback: bool = True
    max_cost_per_request_usd: (
        Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=10)] | None
    ) = None


class AccessPolicyOut(AccessPolicyIn):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: uuid.UUID | None = None
    organization_id: uuid.UUID
    project_id: uuid.UUID | None = None
    updated_at: datetime | None = None


class CandidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelRef
    priority: Annotated[int, Field(ge=-1000, le=1000)] = 0
    weight: Annotated[int, Field(ge=0, le=10_000)] = 1
    timeout_s: Annotated[float, Field(gt=0, le=600)] | None = None


class ConstraintsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_cost_usd: Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=10)] | None = None
    max_latency_ms: Annotated[int, Field(gt=0, le=600_000)] | None = None


class FallbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_candidates: Annotated[int, Field(ge=1, le=5)] = 3


class RetryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts_per_candidate: Annotated[int, Field(ge=1, le=5)] | None = None
    max_total_attempts: Annotated[int, Field(ge=1, le=10)] | None = None
    base_delay_s: Annotated[float, Field(ge=0, le=10)] | None = None
    max_delay_s: Annotated[float, Field(ge=0, le=30)] | None = None


class RoutingPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PolicyName
    description: Annotated[str, Field(max_length=500)] | None = None
    project_id: uuid.UUID | None = None
    strategy: Strategy
    candidates: Annotated[list[CandidateIn], Field(min_length=1, max_length=20)]
    constraints: ConstraintsIn = Field(default_factory=ConstraintsIn)
    fallback: FallbackIn = Field(default_factory=FallbackIn)
    retry: RetryIn = Field(default_factory=RetryIn)
    allow_client_override: bool = False
    enabled: bool = True

    @field_validator("candidates")
    @classmethod
    def _unique(cls, v: list[CandidateIn]) -> list[CandidateIn]:
        refs = [c.model for c in v]
        if len(refs) != len(set(refs)):
            raise ValueError("candidate models must be unique")
        return v

    @field_validator("name")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        if v == "auto":
            raise ValueError("'auto' is reserved; name the policy 'default' to change auto")
        return v

    def jsonb(self) -> dict[str, Any]:
        return {
            "candidates": [c.model_dump(mode="json", exclude_none=True) for c in self.candidates],
            "constraints": self.constraints.model_dump(mode="json", exclude_none=True),
            "fallback": self.fallback.model_dump(mode="json"),
            "retry": self.retry.model_dump(mode="json", exclude_none=True),
        }


class RoutingPolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID | None
    project_id: uuid.UUID | None
    name: str
    description: str | None
    strategy: str
    candidates: list[dict[str, Any]]
    constraints: dict[str, Any]
    fallback: dict[str, Any]
    retry: dict[str, Any]
    allow_client_override: bool
    version: int
    enabled: bool
    created_at: datetime
    updated_at: datetime


class SimulateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    request: GatewayChatRequest

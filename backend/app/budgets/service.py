"""Budget administration (tenant-scoped CRUD plus live status)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from decimal import Decimal

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.budgets.manager import BudgetManager, BudgetSpec, period_key, period_start
from app.budgets.schemas import (
    BudgetAlertOut,
    BudgetCreate,
    BudgetOut,
    BudgetStatus,
    BudgetUpdate,
)
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError
from app.database.models import ApiKey, BudgetAlert, BudgetAllocation, Project
from app.tenants.organizations import require_role
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role


class BudgetAdminService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(self, org_id: uuid.UUID) -> Sequence[BudgetAllocation]:
        return (
            await self.session.scalars(
                select(BudgetAllocation)
                .where(BudgetAllocation.organization_id == org_id)
                .order_by(BudgetAllocation.id)
            )
        ).all()

    async def get(self, org_id: uuid.UUID, budget_id: uuid.UUID) -> BudgetAllocation:
        row = await self.session.scalar(
            select(BudgetAllocation).where(
                BudgetAllocation.id == budget_id, BudgetAllocation.organization_id == org_id
            )
        )
        if row is None:
            raise NotFoundError("Budget not found.", code="budget_not_found")
        return row

    async def _scope_id(self, org_id: uuid.UUID, body: BudgetCreate) -> uuid.UUID:
        if body.scope_type == "organization":
            if body.scope_id not in (None, org_id):
                raise InvalidRequestError("scope_id must be omitted for organization budgets.")
            return org_id
        if body.scope_id is None:
            raise InvalidRequestError(
                f"scope_id is required for {body.scope_type} budgets.", param="scope_id"
            )
        model = Project if body.scope_type == "project" else ApiKey
        found = await self.session.scalar(
            select(model.id).where(model.id == body.scope_id, model.organization_id == org_id)
        )
        if found is None:
            raise InvalidRequestError(
                f"Unknown {body.scope_type} in this organization.",
                code="unknown_scope",
                param="scope_id",
            )
        return body.scope_id

    async def create(self, access: OrgAccess, body: BudgetCreate) -> BudgetAllocation:
        require_role(access, Role.ADMIN)
        org_id = access.organization_id
        row = BudgetAllocation(
            organization_id=org_id,
            name=body.name,
            scope_type=body.scope_type,
            scope_id=await self._scope_id(org_id, body),
            period=body.period,
            limit_usd=body.limit_usd,
            warn_thresholds=body.warn_thresholds,
            hard_limit=body.hard_limit,
            enabled=body.enabled,
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_budget_allocations_scope_period"):
                raise ConflictError(
                    "A budget for this scope and period already exists.", code="budget_exists"
                ) from exc
            raise
        record_audit(
            self.session,
            actor=access.actor,
            action="budget.created",
            organization_id=org_id,
            target_type="budget",
            target_id=row.id,
            changes=body.model_dump(mode="json"),
        )
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def update(
        self, access: OrgAccess, budget_id: uuid.UUID, body: BudgetUpdate
    ) -> BudgetAllocation:
        require_role(access, Role.ADMIN)
        row = await self.get(access.organization_id, budget_id)
        changes = body.model_dump(exclude_unset=True, mode="json")
        for field, value in body.model_dump(exclude_unset=True).items():
            if value is None and field != "name":
                continue
            setattr(row, field, value)
        record_audit(
            self.session,
            actor=access.actor,
            action="budget.updated",
            organization_id=access.organization_id,
            target_type="budget",
            target_id=row.id,
            changes=changes,
        )
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(self, access: OrgAccess, budget_id: uuid.UUID) -> None:
        require_role(access, Role.ADMIN)
        row = await self.get(access.organization_id, budget_id)
        await self.session.delete(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="budget.deleted",
            organization_id=access.organization_id,
            target_type="budget",
            target_id=budget_id,
        )
        await self.session.commit()

    async def status(
        self, access: OrgAccess, budget_id: uuid.UUID, manager: BudgetManager
    ) -> BudgetStatus:
        row = await self.get(access.organization_id, budget_id)
        spec = BudgetSpec.from_row(row)
        now = manager.now()
        pkey = period_key(spec.period, now)
        try:
            live = await manager.live_state(spec)
        except RedisError:
            live = None
        if live is not None:
            spent, reserved = live
            source = "redis"
        else:
            spent, reserved = await manager.spent_from_db(spec, now), None
            source = "database"
        alerts = (
            await self.session.scalars(
                select(BudgetAlert)
                .where(BudgetAlert.budget_id == row.id, BudgetAlert.period_key == pkey)
                .order_by(BudgetAlert.threshold)
            )
        ).all()
        committed = spent + (reserved or Decimal(0))
        return BudgetStatus(
            budget=BudgetOut.model_validate(row),
            period_key=pkey,
            period_start=period_start(spec.period, now),
            spent_usd=spent,
            reserved_usd=reserved,
            remaining_usd=max(Decimal(0), spec.limit_usd - committed),
            used_ratio=(spent / spec.limit_usd).quantize(Decimal("0.0001")),
            source=source,
            alerts=[BudgetAlertOut.model_validate(a) for a in alerts],
        )

"""Management of ``limit_policies`` (organization scopes and the platform-wide global row)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import Actor, record_audit
from app.core.errors import InvalidRequestError
from app.database.models import ApiKey, LimitPolicy, Project
from app.rate_limiting.schemas import LimitsPut, LimitValuesIn
from app.tenants.organizations import require_role
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role


class LimitAdminService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_org(self, org_id: uuid.UUID) -> Sequence[LimitPolicy]:
        return (
            await self.session.scalars(
                select(LimitPolicy)
                .where(LimitPolicy.organization_id == org_id)
                .order_by(LimitPolicy.scope_type, LimitPolicy.id)
            )
        ).all()

    async def _validate_scopes(self, org_id: uuid.UUID, body: LimitsPut) -> None:
        seen: set[tuple[str, uuid.UUID | None]] = set()
        projects = {i.scope_id for i in body.limits if i.scope_type == "project"}
        keys = {i.scope_id for i in body.limits if i.scope_type == "api_key"}
        if projects:
            found = set(
                (
                    await self.session.scalars(
                        select(Project.id).where(
                            Project.organization_id == org_id, Project.id.in_(projects)
                        )
                    )
                ).all()
            )
            if missing := projects - found:
                raise InvalidRequestError(
                    f"Unknown project in this organization: {sorted(map(str, missing))[0]}",
                    code="unknown_scope",
                )
        if keys:
            found = set(
                (
                    await self.session.scalars(
                        select(ApiKey.id).where(
                            ApiKey.organization_id == org_id, ApiKey.id.in_(keys)
                        )
                    )
                ).all()
            )
            if missing := keys - found:
                raise InvalidRequestError(
                    f"Unknown API key in this organization: {sorted(map(str, missing))[0]}",
                    code="unknown_scope",
                )
        for item in body.limits:
            ident = (item.scope_type, item.scope_id)
            if ident in seen:
                raise InvalidRequestError("Each scope may appear once.", code="duplicate_scope")
            seen.add(ident)

    async def put_org(self, access: OrgAccess, body: LimitsPut) -> Sequence[LimitPolicy]:
        require_role(access, Role.ADMIN)
        org_id = access.organization_id
        await self._validate_scopes(org_id, body)
        before = [_row_dict(r) for r in await self.list_org(org_id)]
        await self.session.execute(delete(LimitPolicy).where(LimitPolicy.organization_id == org_id))
        for item in body.limits:
            scope_id = org_id if item.scope_type == "organization" else item.scope_id
            self.session.add(
                LimitPolicy(
                    organization_id=org_id,
                    scope_type=item.scope_type,
                    scope_id=scope_id,
                    **item.model_dump(exclude={"scope_type", "scope_id"}),
                )
            )
        await self.session.flush()
        record_audit(
            self.session,
            actor=access.actor,
            action="limits.replaced",
            organization_id=org_id,
            target_type="organization",
            target_id=org_id,
            changes={"before": before, "after": [i.model_dump(mode="json") for i in body.limits]},
        )
        await self.session.commit()
        return await self.list_org(org_id)

    async def get_global(self) -> LimitPolicy | None:
        return await self.session.scalar(
            select(LimitPolicy).where(LimitPolicy.scope_type == "global")
        )

    async def put_global(self, actor: Actor, body: LimitValuesIn) -> LimitPolicy | None:
        row = await self.get_global()
        values = body.model_dump()
        if all(v is None for v in values.values()):
            if row is not None:
                await self.session.delete(row)
        else:
            if row is None:
                row = LimitPolicy(scope_type="global")
                self.session.add(row)
            for field, value in values.items():
                setattr(row, field, value)
        record_audit(
            self.session,
            actor=actor,
            action="limits.global_updated",
            organization_id=None,
            target_type="limits",
            target_id="global",
            changes=values,
        )
        await self.session.commit()
        if row is not None and row in self.session:
            await self.session.refresh(row)
            return row
        return None


def _row_dict(r: LimitPolicy) -> dict[str, object]:
    return {
        "scope_type": r.scope_type,
        "scope_id": str(r.scope_id) if r.scope_id else None,
        "rpm": r.rpm,
        "tpm": r.tpm,
        "max_concurrent": r.max_concurrent,
        "daily_tokens": r.daily_tokens,
        "monthly_tokens": r.monthly_tokens,
    }

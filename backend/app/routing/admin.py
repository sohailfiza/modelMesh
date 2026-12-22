"""Management of access policies and routing policies (tenant and platform scope)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import Actor, record_audit
from app.catalog.snapshot import load_snapshot
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError
from app.database.models import AccessPolicy, RoutingPolicy
from app.routing.schemas import AccessPolicyIn, AccessPolicyOut, RoutingPolicyIn
from app.tenants.organizations import require_role
from app.tenants.principals import OrgAccess
from app.tenants.projects import ProjectService
from app.tenants.rbac import Role

_POLICY_UNIQUE = "uq_routing_policies_scope_name"


class PolicyAdminService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- access policies ------------------------------------------------------------------

    async def _access_row(
        self, org_id: uuid.UUID, project_id: uuid.UUID | None
    ) -> AccessPolicy | None:
        stmt = select(AccessPolicy).where(AccessPolicy.organization_id == org_id)
        stmt = stmt.where(
            AccessPolicy.project_id.is_(None)
            if project_id is None
            else AccessPolicy.project_id == project_id
        )
        return await self.session.scalar(stmt)

    async def get_access(self, access: OrgAccess, project_id: uuid.UUID | None) -> AccessPolicyOut:
        if project_id is not None:
            await ProjectService(self.session).get(access, project_id)
        row = await self._access_row(access.organization_id, project_id)
        if row is None:  # no row = everything allowed
            return AccessPolicyOut(organization_id=access.organization_id, project_id=project_id)
        return AccessPolicyOut.model_validate(row)

    async def put_access(
        self, access: OrgAccess, project_id: uuid.UUID | None, body: AccessPolicyIn
    ) -> AccessPolicyOut:
        require_role(access, Role.ADMIN)
        if project_id is not None:
            await ProjectService(self.session).get(access, project_id)
        row = await self._access_row(access.organization_id, project_id)
        if row is None:
            row = AccessPolicy(organization_id=access.organization_id, project_id=project_id)
            self.session.add(row)
        for field, value in body.model_dump().items():
            setattr(row, field, value)
        record_audit(
            self.session,
            actor=access.actor,
            action="access_policy.update",
            organization_id=access.organization_id,
            target_type="project" if project_id else "organization",
            target_id=project_id or access.organization_id,
            changes=body.model_dump(mode="json"),
        )
        await self.session.commit()
        await self.session.refresh(row)
        return AccessPolicyOut.model_validate(row)

    # --- routing policies -----------------------------------------------------------------

    async def _validate_candidates(self, body: RoutingPolicyIn) -> None:
        catalog = await load_snapshot(self.session)
        unknown = [c.model for c in body.candidates if catalog.get(c.model) is None]
        if unknown:
            raise InvalidRequestError(
                f"Unknown model(s) in candidates: {', '.join(unknown)}",
                code="unknown_model",
                param="candidates",
            )

    async def list_routing(self, org_id: uuid.UUID | None) -> list[RoutingPolicy]:
        stmt = select(RoutingPolicy).where(
            RoutingPolicy.organization_id.is_(None)
            if org_id is None
            else RoutingPolicy.organization_id == org_id
        )
        return list(await self.session.scalars(stmt.order_by(RoutingPolicy.name)))

    async def get_routing(self, org_id: uuid.UUID | None, policy_id: uuid.UUID) -> RoutingPolicy:
        row = await self.session.get(RoutingPolicy, policy_id)
        if row is None or row.organization_id != org_id:
            raise NotFoundError("Routing policy not found.")  # also for other tenants' rows
        return row

    async def create_routing(
        self, actor: Actor, org_id: uuid.UUID | None, body: RoutingPolicyIn
    ) -> RoutingPolicy:
        if org_id is None and body.project_id is not None:
            raise InvalidRequestError("Platform policies cannot target a project.")
        await self._validate_candidates(body)
        row = RoutingPolicy(
            organization_id=org_id,
            project_id=body.project_id,
            name=body.name,
            description=body.description,
            strategy=body.strategy,
            allow_client_override=body.allow_client_override,
            enabled=body.enabled,
            **body.jsonb(),
        )
        self.session.add(row)
        await self._commit_with_audit(actor, org_id, row, "routing_policy.create", body)
        return row

    async def update_routing(
        self, actor: Actor, org_id: uuid.UUID | None, policy_id: uuid.UUID, body: RoutingPolicyIn
    ) -> RoutingPolicy:
        row = await self.get_routing(org_id, policy_id)
        if org_id is None and body.project_id is not None:
            raise InvalidRequestError("Platform policies cannot target a project.")
        await self._validate_candidates(body)
        row.project_id = body.project_id
        row.name = body.name
        row.description = body.description
        row.strategy = body.strategy
        row.allow_client_override = body.allow_client_override
        row.enabled = body.enabled
        for field, value in body.jsonb().items():
            setattr(row, field, value)
        row.version += 1
        await self._commit_with_audit(actor, org_id, row, "routing_policy.update", body)
        return row

    async def delete_routing(
        self, actor: Actor, org_id: uuid.UUID | None, policy_id: uuid.UUID
    ) -> None:
        row = await self.get_routing(org_id, policy_id)
        await self.session.delete(row)
        record_audit(
            self.session,
            actor=actor,
            action="routing_policy.delete",
            organization_id=org_id,
            target_type="routing_policy",
            target_id=policy_id,
            changes={"name": row.name},
        )
        await self.session.commit()

    async def _commit_with_audit(
        self,
        actor: Actor,
        org_id: uuid.UUID | None,
        row: RoutingPolicy,
        action: str,
        body: RoutingPolicyIn,
    ) -> None:
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, _POLICY_UNIQUE):
                raise ConflictError(
                    f"A routing policy named '{body.name}' already exists in this scope.",
                    code="policy_exists",
                    param="name",
                ) from exc
            raise
        record_audit(
            self.session,
            actor=actor,
            action=action,
            organization_id=org_id,
            target_type="routing_policy",
            target_id=row.id,
            changes={"name": body.name, "strategy": body.strategy, "version": row.version},
        )
        await self.session.commit()
        await self.session.refresh(row)

    async def check_project(self, access: OrgAccess, project_id: uuid.UUID | None) -> None:
        if project_id is not None:
            await ProjectService(self.session).get(access, project_id)

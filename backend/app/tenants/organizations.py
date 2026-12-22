"""Organizations and memberships."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.caching.schemas import validate_cache_settings
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError, PermissionDeniedError
from app.core.ids import uuid7
from app.core.time import utcnow
from app.database.models import Membership, Organization, User
from app.gateway.payloads import PayloadLoggingSettings
from app.tenants.principals import OrgAccess, UserPrincipal
from app.tenants.rbac import Role
from app.tenants.schemas import MemberOut, OrganizationUpdate
from app.tenants.slugs import slugify

# Org settings keys accepted through the API. Keys with a schema are validated on write.
ALLOWED_ORG_SETTINGS = frozenset(
    {
        "payload_logging",
        "retention_days",
        "audit_retention_days",
        "redis_failure_mode",
        "budget_fail_open",
        "cache",
    }
)

# Retention bounds. Request logs must outlive a monthly budget period (reconciliation reads the
# current month's usage records); audit logs are kept at least 90 days.
RETENTION_BOUNDS = {"retention_days": (31, 3650), "audit_retention_days": (90, 3650)}


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate the keys that have a schema (shared by organization and project settings)."""
    out = dict(settings)
    if "cache" in out:
        try:
            out["cache"] = validate_cache_settings(out["cache"])
        except ValidationError as exc:
            raise InvalidRequestError(
                f"Invalid settings.cache: {exc.errors()[0]['msg']}.", param="settings.cache"
            ) from exc
    if "payload_logging" in out:
        try:
            out["payload_logging"] = PayloadLoggingSettings.model_validate(
                out["payload_logging"]
            ).model_dump()
        except ValidationError as exc:
            raise InvalidRequestError(
                f"Invalid settings.payload_logging: {exc.errors()[0]['msg']}.",
                param="settings.payload_logging",
            ) from exc
    for key, (low, high) in RETENTION_BOUNDS.items():
        value = out.get(key)
        if (
            key in out
            and value is not None
            and (isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high)
        ):
            raise InvalidRequestError(
                f"settings.{key} must be null (keep indefinitely) or an integer from {low} to "
                f"{high}.",
                param=f"settings.{key}",
            )
    if "budget_fail_open" in out and not isinstance(out["budget_fail_open"], bool):
        raise InvalidRequestError(
            "settings.budget_fail_open must be a boolean.", param="settings.budget_fail_open"
        )
    return out


@dataclass(frozen=True, slots=True)
class OrgWithRole:
    organization: Organization
    role: Role | None


class OrganizationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- Access resolution (used by the API layer's RBAC dependency) ----------------------

    async def resolve_access(self, principal: UserPrincipal, org_id: uuid.UUID) -> OrgAccess:
        """Return the caller's role in ``org_id``.

        Non-members get 404, not 403, so organization ids cannot be probed.
        """
        role = await self.session.scalar(
            select(Membership.role)
            .join(Organization, Organization.id == Membership.organization_id)
            .where(
                Membership.organization_id == org_id,
                Membership.user_id == principal.user_id,
                Organization.deleted_at.is_(None),
            )
        )
        if role is None:
            raise NotFoundError("Organization not found.")
        return OrgAccess(principal=principal, organization_id=org_id, role=Role(role))

    # --- Organizations --------------------------------------------------------------------

    async def create(self, principal: UserPrincipal, name: str, slug: str | None) -> Organization:
        org = Organization(id=uuid7(), name=name, slug=slug or slugify(name), settings={})
        self.session.add(org)
        try:
            # Flush first: no ORM relationships are declared, so dependents must not be
            # inserted before their parent row.
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_organizations_slug"):
                raise ConflictError(
                    "An organization with this slug already exists.",
                    code="slug_taken",
                    param="slug",
                ) from exc
            raise
        self.session.add(
            Membership(
                id=uuid7(), organization_id=org.id, user_id=principal.user_id, role=Role.OWNER
            )
        )
        record_audit(
            self.session,
            actor=principal.actor,
            action="organization.create",
            organization_id=org.id,
            target_type="organization",
            target_id=org.id,
            changes={"name": name, "slug": org.slug},
        )
        await self.session.commit()
        return org

    async def list_for_user(self, principal: UserPrincipal) -> list[OrgWithRole]:
        rows = await self.session.execute(
            select(Organization, Membership.role)
            .join(Membership, Membership.organization_id == Organization.id)
            .where(Membership.user_id == principal.user_id, Organization.deleted_at.is_(None))
            .order_by(Organization.name)
        )
        return [OrgWithRole(org, Role(role)) for org, role in rows.all()]

    async def list_all(self, principal: UserPrincipal) -> list[OrgWithRole]:
        """Platform-admin view: every active organization (metadata only)."""
        if not principal.is_platform_admin:
            raise PermissionDeniedError(
                "Platform admin role required.", code="platform_admin_required"
            )
        mine = {o.organization.id: o.role for o in await self.list_for_user(principal)}
        orgs = await self.session.scalars(
            select(Organization)
            .where(Organization.deleted_at.is_(None))
            .order_by(Organization.name)
        )
        return [OrgWithRole(o, mine.get(o.id)) for o in orgs]

    async def get(self, access: OrgAccess) -> Organization:
        org = await self.session.get(Organization, access.organization_id)
        if org is None or org.deleted_at is not None:
            raise NotFoundError("Organization not found.")
        return org

    async def update(self, access: OrgAccess, patch: OrganizationUpdate) -> Organization:
        _require(access, Role.ADMIN)
        org = await self.get(access)
        changes: dict[str, object] = {}
        if patch.name is not None and patch.name != org.name:
            changes["name"] = {"from": org.name, "to": patch.name}
            org.name = patch.name
        if patch.settings is not None:
            unknown = set(patch.settings) - ALLOWED_ORG_SETTINGS
            if unknown:
                raise InvalidRequestError(
                    f"Unknown settings: {', '.join(sorted(unknown))}.", param="settings"
                )
            new = validate_settings(patch.settings)
            changes["settings"] = {"from": org.settings, "to": new}
            org.settings = {**org.settings, **new}
        if changes:
            record_audit(
                self.session,
                actor=access.actor,
                action="organization.update",
                organization_id=org.id,
                target_type="organization",
                target_id=org.id,
                changes=changes,
            )
            await self.session.commit()
        return org

    async def soft_delete(self, access: OrgAccess) -> None:
        _require(access, Role.OWNER)
        org = await self.get(access)
        org.deleted_at = utcnow()
        record_audit(
            self.session,
            actor=access.actor,
            action="organization.delete",
            organization_id=org.id,
            target_type="organization",
            target_id=org.id,
        )
        await self.session.commit()

    # --- Members --------------------------------------------------------------------------

    async def list_members(self, access: OrgAccess) -> list[MemberOut]:
        rows = await self.session.execute(
            select(User, Membership)
            .join(Membership, Membership.user_id == User.id)
            .where(Membership.organization_id == access.organization_id)
            .order_by(User.email)
        )
        return [
            MemberOut(
                user_id=u.id,
                email=u.email,
                display_name=u.display_name,
                role=Role(m.role),
                joined_at=m.created_at,
            )
            for u, m in rows.all()
        ]

    async def add_member(self, access: OrgAccess, email: str, role: Role) -> MemberOut:
        _require(access, Role.ADMIN)
        _require_can_grant(access, role)
        user = await self.session.scalar(select(User).where(User.email == email.lower()))
        if user is None or user.deactivated_at is not None:
            raise NotFoundError("No active user with that email.", code="user_not_found")
        membership = Membership(
            id=uuid7(), organization_id=access.organization_id, user_id=user.id, role=role
        )
        self.session.add(membership)
        record_audit(
            self.session,
            actor=access.actor,
            action="member.add",
            organization_id=access.organization_id,
            target_type="user",
            target_id=user.id,
            changes={"role": role},
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_memberships_organization_id_user_id"):
                raise ConflictError("User is already a member.", code="already_member") from exc
            raise
        return MemberOut(
            user_id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=role,
            joined_at=membership.created_at or utcnow(),
        )

    async def _get_membership(self, access: OrgAccess, user_id: uuid.UUID) -> Membership:
        membership = await self.session.scalar(
            select(Membership)
            .where(
                Membership.organization_id == access.organization_id, Membership.user_id == user_id
            )
            .with_for_update()
        )
        if membership is None:
            raise NotFoundError("Member not found.")
        return membership

    async def _owner_count(self, org_id: uuid.UUID) -> int:
        # Lock owner rows so two concurrent demotions cannot both pass the "last owner" check.
        owners = await self.session.scalars(
            select(Membership.id)
            .where(Membership.organization_id == org_id, Membership.role == Role.OWNER)
            .with_for_update()
        )
        return len(owners.all())

    async def update_member(self, access: OrgAccess, user_id: uuid.UUID, role: Role) -> None:
        _require(access, Role.ADMIN)
        membership = await self._get_membership(access, user_id)
        current = Role(membership.role)
        # Only owners may change an owner's role, or grant ownership.
        _require_can_grant(access, current)
        _require_can_grant(access, role)
        demoting_owner = current is Role.OWNER and role is not Role.OWNER
        if demoting_owner and await self._owner_count(access.organization_id) <= 1:
            raise ConflictError("An organization must keep at least one owner.", code="last_owner")
        membership.role = role
        record_audit(
            self.session,
            actor=access.actor,
            action="member.update_role",
            organization_id=access.organization_id,
            target_type="user",
            target_id=user_id,
            changes={"role": {"from": current, "to": role}},
        )
        await self.session.commit()

    async def remove_member(self, access: OrgAccess, user_id: uuid.UUID) -> None:
        if user_id != access.principal.user_id:
            _require(access, Role.ADMIN)
        membership = await self._get_membership(access, user_id)
        current = Role(membership.role)
        if user_id != access.principal.user_id:
            _require_can_grant(access, current)
        if current is Role.OWNER and await self._owner_count(access.organization_id) <= 1:
            raise ConflictError("An organization must keep at least one owner.", code="last_owner")
        await self.session.delete(membership)
        record_audit(
            self.session,
            actor=access.actor,
            action="member.remove",
            organization_id=access.organization_id,
            target_type="user",
            target_id=user_id,
        )
        await self.session.commit()


def _require(access: OrgAccess, minimum: Role) -> None:
    if not access.role.at_least(minimum):
        raise PermissionDeniedError(f"Requires the {minimum.value} role or higher.")


def _require_can_grant(access: OrgAccess, role: Role) -> None:
    """Admins can manage roles up to admin; only owners can grant or modify ownership."""
    if role is Role.OWNER and access.role is not Role.OWNER:
        raise PermissionDeniedError("Only owners can grant or modify the owner role.")


require_role = _require

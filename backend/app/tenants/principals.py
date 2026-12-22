"""Authenticated identities passed from the API layer into services."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.audit.service import Actor, RequestMeta
from app.tenants.rbac import ApiKeyScope, Role


@dataclass(frozen=True, slots=True)
class UserPrincipal:
    user_id: uuid.UUID
    email: str
    is_platform_admin: bool
    meta: RequestMeta

    @property
    def actor(self) -> Actor:
        return Actor(type="user", id=self.user_id, meta=self.meta)


@dataclass(frozen=True, slots=True)
class OrgAccess:
    """A user acting within one organization, with their role there."""

    principal: UserPrincipal
    organization_id: uuid.UUID
    role: Role

    @property
    def actor(self) -> Actor:
        return self.principal.actor


@dataclass(frozen=True, slots=True)
class ApiKeyPrincipal:
    """The tenant context of a gateway request (TenantContext in the design docs).

    ``api_key_id`` is None for internal callers (evaluation runs, prompt tests) that act for a
    project without an API key."""

    api_key_id: uuid.UUID | None
    organization_id: uuid.UUID
    project_id: uuid.UUID
    scopes: frozenset[str]

    def has_scope(self, scope: ApiKeyScope) -> bool:
        return scope.value in self.scopes

    @classmethod
    def internal(cls, organization_id: uuid.UUID, project_id: uuid.UUID) -> ApiKeyPrincipal:
        """A project principal for platform-initiated calls (evaluation runs, prompt tests)."""
        return cls(
            api_key_id=None,
            organization_id=organization_id,
            project_id=project_id,
            scopes=frozenset({ApiKeyScope.CHAT.value}),
        )

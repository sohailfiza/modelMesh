from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.tenants.rbac import ApiKeyScope, Role
from app.tenants.slugs import SLUG_RE

_PASSWORD = Field(min_length=12, max_length=256)


def _validate_slug(value: str | None) -> str | None:
    if value is not None and not SLUG_RE.match(value):
        raise ValueError("slug must be lowercase letters, digits and hyphens (max 63 chars)")
    return value


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Auth -----------------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = _PASSWORD
    display_name: str | None = Field(default=None, max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = _PASSWORD


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int


class MembershipOut(BaseModel):
    organization_id: uuid.UUID
    organization_name: str
    organization_slug: str
    role: Role


class UserOut(ORMModel):
    id: uuid.UUID
    email: str
    display_name: str | None
    is_platform_admin: bool
    created_at: datetime


class MeResponse(BaseModel):
    user: UserOut
    memberships: list[MembershipOut]


class CreateUserRequest(SignupRequest):
    is_platform_admin: bool = False


# --- Organizations & members ----------------------------------------------------------------


class OrganizationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str | None = None

    _slug = field_validator("slug")(_validate_slug)


class OrganizationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict[str, Any] | None = None


class OrganizationOut(ORMModel):
    id: uuid.UUID
    name: str
    slug: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class OrganizationWithRole(OrganizationOut):
    role: Role | None = None


class MemberAdd(BaseModel):
    email: EmailStr
    role: Role = Role.VIEWER


class MemberUpdate(BaseModel):
    role: Role


class MemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str | None
    role: Role
    joined_at: datetime


# --- Projects --------------------------------------------------------------------------------


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)

    _slug = field_validator("slug")(_validate_slug)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict[str, Any] | None = None


class ProjectOut(ORMModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    slug: str
    settings: dict[str, Any]
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


# --- API keys --------------------------------------------------------------------------------


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    scopes: list[ApiKeyScope] | None = None
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def _tz_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return value


class ApiKeyOut(ORMModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    key: str = Field(description="The plaintext key. Shown only once; store it securely.")

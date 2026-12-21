"""Import every ORM model so ``Base.metadata`` is complete (used by Alembic and tests)."""

from app.database.models.audit import AuditLog
from app.database.models.tenancy import (
    ApiKey,
    Membership,
    Organization,
    Project,
    RefreshToken,
    User,
)

__all__ = ["ApiKey", "AuditLog", "Membership", "Organization", "Project", "RefreshToken", "User"]

# Tables whose rows belong to exactly one tenant. Used by the tenant-isolation metadata test.
TENANT_SCOPED_TABLES = frozenset({"memberships", "projects", "api_keys"})

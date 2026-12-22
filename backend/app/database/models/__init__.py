"""Import every ORM model so ``Base.metadata`` is complete (used by Alembic and tests)."""

from app.database.models.audit import AuditLog
from app.database.models.cache import SemanticCacheEntry
from app.database.models.catalog import LLMModel, ModelPricing, Provider
from app.database.models.policies import AccessPolicy, RoutingPolicy
from app.database.models.requests import RequestAttempt, RequestLog
from app.database.models.tenancy import (
    ApiKey,
    Membership,
    Organization,
    Project,
    RefreshToken,
    User,
)
from app.database.models.usage import (
    BudgetAlert,
    BudgetAllocation,
    BudgetReservation,
    LimitPolicy,
    UsageRecord,
)

__all__ = [
    "AccessPolicy",
    "ApiKey",
    "AuditLog",
    "BudgetAlert",
    "BudgetAllocation",
    "BudgetReservation",
    "LLMModel",
    "LimitPolicy",
    "Membership",
    "ModelPricing",
    "Organization",
    "Project",
    "Provider",
    "RefreshToken",
    "RequestAttempt",
    "RequestLog",
    "RoutingPolicy",
    "SemanticCacheEntry",
    "UsageRecord",
    "User",
]

# Tables whose rows belong to exactly one tenant. Used by the tenant-isolation metadata test.
TENANT_SCOPED_TABLES = frozenset(
    {
        "memberships",
        "projects",
        "api_keys",
        "access_policies",
        "requests",
        "request_attempts",
        "usage_records",
        "budget_allocations",
        "budget_reservations",
        "budget_alerts",
        "semantic_cache_entries",
    }
)
# Tables with a nullable organization_id: NULL = platform-wide row, otherwise tenant-owned.
PLATFORM_OR_TENANT_TABLES = frozenset({"audit_logs", "routing_policies", "limit_policies"})

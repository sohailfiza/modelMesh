"""Import every ORM model so ``Base.metadata`` is complete (used by Alembic and tests)."""

from app.database.models.audit import AuditLog
from app.database.models.cache import SemanticCacheEntry
from app.database.models.catalog import LLMModel, ModelPricing, Provider
from app.database.models.evaluation import (
    EvaluationCase,
    EvaluationDataset,
    EvaluationDatasetVersion,
    EvaluationResult,
    EvaluationRun,
    EvaluationRunTarget,
)
from app.database.models.experiments import (
    Experiment,
    ExperimentAssignment,
    ExperimentVariant,
    RequestFeedback,
)
from app.database.models.jobs import Job
from app.database.models.policies import AccessPolicy, RoutingPolicy
from app.database.models.prompts import Prompt, PromptLabel, PromptVersion
from app.database.models.requests import RequestAttempt, RequestLog, RequestPayload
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
    "EvaluationCase",
    "EvaluationDataset",
    "EvaluationDatasetVersion",
    "EvaluationResult",
    "EvaluationRun",
    "EvaluationRunTarget",
    "Experiment",
    "ExperimentAssignment",
    "ExperimentVariant",
    "Job",
    "LLMModel",
    "LimitPolicy",
    "Membership",
    "ModelPricing",
    "Organization",
    "Project",
    "Prompt",
    "PromptLabel",
    "PromptVersion",
    "Provider",
    "RefreshToken",
    "RequestAttempt",
    "RequestFeedback",
    "RequestLog",
    "RequestPayload",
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
        "request_payloads",
        "usage_records",
        "budget_allocations",
        "budget_reservations",
        "budget_alerts",
        "semantic_cache_entries",
        "evaluation_datasets",
        "evaluation_dataset_versions",
        "evaluation_cases",
        "evaluation_runs",
        "evaluation_run_targets",
        "evaluation_results",
        "prompts",
        "prompt_versions",
        "prompt_labels",
        "experiments",
        "experiment_variants",
        "experiment_assignments",
        "request_feedback",
    }
)
# Tables with a nullable organization_id: NULL = platform-wide row, otherwise tenant-owned.
PLATFORM_OR_TENANT_TABLES = frozenset({"audit_logs", "routing_policies", "limit_policies", "jobs"})

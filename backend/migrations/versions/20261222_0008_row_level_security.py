"""row level security

Defense in depth for tenant isolation (ADR-0010). Tenant-scoped transactions run as the
``modelmesh_tenant`` role with ``modelmesh.org_id`` set (``app.database.tenant_scope``); the
policies below then restrict every tenant table to that organization. Sessions that are not
tenant-scoped (platform admin, worker maintenance, migrations) run as the table owner, which RLS
does not restrict.

The role is cluster-wide, so it is created only if missing and is not dropped on downgrade (other
databases on the same server, such as the test database, may use it). Creating it requires the
CREATEROLE privilege; on managed Postgres create it beforehand (docs/SECURITY.md).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-22 11:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "modelmesh_tenant"
ORG = "NULLIF(current_setting('modelmesh.org_id', true), '')::uuid"

# Snapshot of app.database.models.TENANT_SCOPED_TABLES at this revision (migrations are static).
TENANT_TABLES = (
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
)
# organization_id NULL marks a platform-wide row: readable by every tenant, writable by none.
PLATFORM_OR_TENANT_TABLES = ("audit_logs", "routing_policies", "limit_policies", "jobs")


def upgrade() -> None:
    exists = op.get_bind().execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": ROLE}
    )
    if exists.scalar() is None:
        op.execute(f"CREATE ROLE {ROLE} NOLOGIN")
    # The application's login role must be able to switch to the tenant role.
    op.execute(f"GRANT {ROLE} TO CURRENT_USER")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {ROLE}")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {ROLE}")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {ROLE}"
    )
    # The audit log is append-only for tenant-scoped work.
    op.execute(f"REVOKE UPDATE, DELETE ON audit_logs FROM {ROLE}")
    op.execute(f"REVOKE ALL ON alembic_version FROM {ROLE}")

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} TO {ROLE} "
            f"USING (organization_id = {ORG}) WITH CHECK (organization_id = {ORG})"
        )
    for table in PLATFORM_OR_TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_read ON {table} FOR SELECT TO {ROLE} "
            f"USING (organization_id = {ORG} OR organization_id IS NULL)"
        )
        op.execute(
            f"CREATE POLICY tenant_insert ON {table} FOR INSERT TO {ROLE} "
            f"WITH CHECK (organization_id = {ORG})"
        )
        op.execute(
            f"CREATE POLICY tenant_update ON {table} FOR UPDATE TO {ROLE} "
            f"USING (organization_id = {ORG}) WITH CHECK (organization_id = {ORG})"
        )
        op.execute(
            f"CREATE POLICY tenant_delete ON {table} FOR DELETE TO {ROLE} "
            f"USING (organization_id = {ORG})"
        )
    # Organizations have no organization_id: a tenant sees only its own row.
    op.execute("ALTER TABLE organizations ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON organizations TO {ROLE} "
        f"USING (id = {ORG}) WITH CHECK (id = {ORG})"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON organizations")
    op.execute("ALTER TABLE organizations DISABLE ROW LEVEL SECURITY")
    for table in PLATFORM_OR_TENANT_TABLES:
        for policy in ("tenant_read", "tenant_insert", "tenant_update", "tenant_delete"):
            op.execute(f"DROP POLICY IF EXISTS {policy} ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {ROLE}"
    )
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")

# ModelMesh — Database Design

> Status:
> - **Implemented:** §3.1 tenancy tables and `audit_logs` (migration `0001`); §3.2 `providers`,
>   `models` and `model_pricing`, §3.3 `access_policies` and `routing_policies`, and §3.5
>   `requests` and `request_attempts` (migration `0002`); `limit_policies`, §3.4 budget tables and
>   `usage_records` (migration `0003`).
> - **Proposals:** every other table. Each arrives with its phase.
>
> This document is updated with every migration that changes it.

## 1. Conventions

- **PostgreSQL 16** with the `pgvector` extension (needed from Phase 5).
- **Case-insensitive identifiers.** Emails are lowercased in the application and enforced with
  `CHECK (email = lower(email))`. Slugs are restricted to `^[a-z0-9-]+$` by a CHECK. This
  replaces the originally proposed `citext`, so the schema needs no contrib extension.
- **Primary keys** are `uuid` (UUIDv7 generated in the app), so ids are time-ordered.
- **Timestamps** are `timestamptz`. `created_at` defaults to `now()`. `updated_at` is maintained
  by the ORM.
- **Tenant scoping**: every tenant-owned table has `organization_id uuid NOT NULL` with an FK, and
  every tenant query filters on it. Composite indexes lead with `organization_id`.
- **Money** is stored as `NUMERIC(20,10)` USD with a `currency char(3) DEFAULT 'USD'`. Redis
  counters use integer micro-USD.
- **Soft deletion** is used only where history must remain resolvable:
  - `organizations.deleted_at`
  - `projects.archived_at`
  - `api_keys.revoked_at`
  - `prompts.archived_at`
  - `users.deactivated_at`

  Everything else is hard-deleted or kept immutable.
- **Constraint naming** follows the SQLAlchemy `naming_convention` (`pk_`, `fk_`, `uq_`, `ix_`,
  `ck_`), so Alembic diffs are stable.
- **Enums** are stored as `text` with `CHECK` constraints rather than native PG enums. That makes
  adding values a non-blocking migration.

## 2. Entity-relationship overview

```mermaid
erDiagram
    organizations ||--o{ memberships : has
    users ||--o{ memberships : has
    users ||--o{ refresh_tokens : has
    organizations ||--o{ projects : owns
    projects ||--o{ api_keys : issues
    organizations ||--o{ access_policies : defines
    organizations ||--o{ routing_policies : defines
    organizations ||--o{ limit_policies : defines
    organizations ||--o{ budget_allocations : defines
    budget_allocations ||--o{ budget_reservations : tracks

    providers ||--o{ models : offers
    models ||--o{ model_pricing : "priced by (versioned)"

    projects ||--o{ requests : receives
    api_keys ||--o{ requests : authenticates
    requests ||--o{ request_attempts : "tried as"
    requests ||--o| request_payloads : "optionally stores"
    requests ||--o{ usage_records : produces
    model_pricing ||--o{ usage_records : "costed with"
    requests ||--o| request_feedback : "rated by"

    projects ||--o{ prompts : contains
    prompts ||--o{ prompt_versions : versions
    prompts ||--o{ prompt_labels : labels
    prompt_labels }o--|| prompt_versions : "points to"

    projects ||--o{ evaluation_datasets : contains
    evaluation_datasets ||--o{ evaluation_dataset_versions : versions
    evaluation_dataset_versions ||--o{ evaluation_cases : contains
    evaluation_dataset_versions ||--o{ evaluation_runs : "evaluated by"
    evaluation_runs ||--o{ evaluation_run_targets : compares
    evaluation_runs ||--o{ evaluation_results : produces
    evaluation_cases ||--o{ evaluation_results : "scored in"

    projects ||--o{ experiments : runs
    experiments ||--o{ experiment_variants : has
    experiments ||--o{ experiment_assignments : records
    requests ||--o| experiment_assignments : "assigned in"

    organizations ||--o{ semantic_cache_entries : caches
    organizations ||--o{ audit_logs : "audited by"
```

## 3. Tables

Column lists show the important fields. The full definitions live in the migrations.

### 3.1 Tenancy and identity

**organizations**: `id`, `name`, `slug varchar(63) UNIQUE` (CHECK lowercase format), `settings jsonb` (cache policy,
`payload_logging`, `retention_days`, `audit_retention_days`, `budget_fail_open`; unknown keys rejected), `created_at`, `updated_at`, `deleted_at`.

**users**: `id`, `email varchar(320) UNIQUE` (CHECK lowercase), `password_hash`, `display_name`, `is_platform_admin bool`,
`last_login_at`, `deactivated_at`, timestamps.

**memberships**: `id`, `organization_id FK`, `user_id FK`, `role CHECK IN
('owner','admin','developer','viewer')`.
- `UNIQUE(organization_id, user_id)`; index on `(user_id)`.

**refresh_tokens**: `id`, `user_id FK`, `family_id`, `token_hash UNIQUE`, `expires_at`,
`revoked_at`, `replaced_by_id`, `created_ip`, `user_agent`.

**projects**: `id`, `organization_id FK`, `name`, `slug`, `settings jsonb` (overrides of org
settings), `archived_at`, timestamps.
- `UNIQUE(organization_id, slug)`.

**api_keys**: `id`, `organization_id FK`, `project_id FK`, `name`, `prefix char(8)`, `key_hash
bytea`, `key_hash_version smallint`, `scopes text[]`, `expires_at`, `last_used_at`, `created_by FK users`, `revoked_at`,
`created_at`.
- `UNIQUE(prefix)`; index on `(organization_id, project_id)`.
- `last_used_at` is updated at most once a minute per key through a Redis-throttled write.

### 3.2 Provider and model registry (global, platform-admin managed)

**providers**: `id`, `slug UNIQUE` (`openai`, `anthropic`, `gemini`, `mock`), `display_name`,
`adapter` (adapter class key), `base_url`, `enabled bool`, `config jsonb` (timeouts and so on;
**never secrets**), timestamps.

**models**: `id`, `provider_id FK`, `name` (gateway-facing, e.g. `gpt-4o-mini`), `provider_model_id`
(vendor id), `capabilities text[]` (`chat`, `streaming`, `json_mode`, `tools`, `vision`),
`context_window int`, `max_output_tokens int`, `default_max_output_tokens int`, `status CHECK IN
('active','deprecated','disabled')`, `metadata jsonb`, timestamps.
- `UNIQUE(provider_id, name)`.

**model_pricing**: `id`, `model_id FK`, `version int`, `input_per_mtok`, `output_per_mtok`,
`cached_input_per_mtok`, `cache_write_per_mtok` (all `NUMERIC(20,10)`), `currency`,
`effective_from`, `effective_to NULL`, `source_url`, `as_of date`, `notes`, `created_by`,
`created_at`.
- `UNIQUE(model_id, version)`.
- A partial unique index on `(model_id) WHERE effective_to IS NULL` guarantees exactly one active
  price.
- *Implemented differently:* no exclusion constraint, because that would need the `btree_gist`
  extension. Overlap is prevented in the application: a price change locks the model row
  (`SELECT … FOR UPDATE`), closes the open version at the new `effective_from`, and refuses
  backdated or non-increasing start times. A CHECK enforces `effective_to > effective_from`.
- The gateway uses the version *in force now* (`effective_from <= now < effective_to`), so a
  scheduled future price does not apply early.

**provider_credentials** *(planned: BYOK)*: `id`, `organization_id FK NULL` (NULL = platform),
`provider_id FK`, `ciphertext bytea`, `nonce`, `key_version`, `created_at`, `revoked_at`.

### 3.3 Policies

**access_policies**: `id`, `organization_id FK`, `project_id FK NULL`, `allowed_providers text[]
NULL` (NULL = all), `denied_providers text[]`, `allowed_models text[] NULL`, `denied_models
text[]`, `allow_cross_provider_fallback bool`, `max_cost_per_request_usd NUMERIC NULL`, timestamps.
- `UNIQUE(organization_id, project_id)`, with `NULLS NOT DISTINCT` so there is one org-level row.

**routing_policies**: `id`, `organization_id FK NULL` (NULL = platform default), `project_id FK
NULL`, `name` (alias, e.g. `fast`, `cheap`, `default`), `strategy`, `candidates jsonb` (`[{model:
"openai/gpt-4o-mini", priority, weight, timeout_s}]`), `constraints jsonb`, `fallback jsonb`
(`enabled`, `max_candidates`), `retry jsonb`, `allow_client_override bool`, `version
int`, `enabled bool`, `description`, timestamps.
- CHECKs: `strategy` is one of the 7 implemented strategies; a `project_id` requires an
  `organization_id`.
- *Implemented differently:* `on_kinds` is not stored. Fallback eligibility per error kind is a
  fixed policy table in code (`providers/errors.py`), so tenants cannot enable fallback on
  client errors.
- `UNIQUE(organization_id, project_id, name) NULLS NOT DISTINCT`.

**limit_policies**: `id`, `organization_id FK NULL` (NULL = global), `scope_type CHECK IN
('global','organization','project','api_key','end_user')`, `scope_id uuid NULL`, `rpm`, `tpm`,
`max_concurrent`, `daily_tokens`, `monthly_tokens` (all `int NULL` = unlimited), timestamps.
- `UNIQUE(scope_type, scope_id) NULLS NOT DISTINCT`. An `end_user` row with a NULL `scope_id` is
  the per-end-user default.
- *Implemented differently:* the unique index is `(organization_id, scope_type, scope_id) NULLS NOT
  DISTINCT`, because per-end-user default rows of different organizations both have a NULL
  `scope_id`. A `scope_shape` CHECK enforces which columns each scope type sets (global: no org,
  no scope id; end_user: org, no scope id; others: both). Organization rows store the org id as
  `scope_id`.

### 3.4 Budgets

**budget_allocations**: `id`, `organization_id FK`, `scope_type CHECK IN
('organization','project','api_key')`, `scope_id uuid`, `period CHECK IN
('daily','monthly','total')`, `limit_usd NUMERIC(20,10)`, `warn_thresholds numeric[]` (default
`{0.5,0.8,0.9}`), `hard_limit bool`, `enabled bool`, timestamps.
- `UNIQUE(scope_type, scope_id, period)`.

**budget_reservations**: `id` (= reservation id), `organization_id`, `request_id`, `budget_ids
uuid[]`, `estimated_cost`, `actual_cost NULL`, `status CHECK IN
('reserved','settled','released','expired')`, `created_at`, `settled_at`.
- Index on `(organization_id, created_at)`.
- Rows are written at settlement time. While a reservation is live it exists only in Redis (see
  ADR-0005).

**budget_alerts**: `id`, `budget_id FK`, `period_key`, `threshold`, `spent_at_crossing`,
`created_at`.
- *Implemented additions:* `budget_allocations.name` (optional label) and
  `budget_alerts.organization_id` (tenant scoping without a join). `budget_reservations.id` equals
  the request id (one reservation per request). Expired reservations, written by the reaper, may
  have no `requests` row, so `request_id` has no foreign key.
- `UNIQUE(budget_id, period_key, threshold)`.

### 3.5 Request log and usage

**requests**: one row per gateway or evaluation call.

| Column group | Columns |
|---|---|
| Identity | `id` (= request_id), `client_request_id`, `organization_id`, `project_id`, `api_key_id NULL`, `end_user` |
| Context | `source CHECK IN ('gateway','evaluation','prompt_test')`, `endpoint`, `requested_model`, `routing_policy_id`, `final_provider`, `final_model_id FK NULL` |
| Status | `status CHECK IN ('success','error','cancelled')`, `http_status`, `error_type`, `error_code` |
| Flags | `stream bool`, `cache_result CHECK IN ('miss','exact','semantic','bypass')`, `cache_similarity` |
| Attempts | `attempt_count`, `fallback_used bool` |
| Timing | `latency_ms`, `ttft_ms` (stream), `gateway_overhead_ms` |
| Tokens | `input_tokens`, `output_tokens`, `cached_input_tokens`, `usage_source` (`provider` \| `estimated`) |
| Cost | `cost_usd` (denormalized from usage for fast analytics) |
| Links | `prompt_version_id FK NULL`, `experiment_id NULL`, `experiment_variant NULL` |
| Routing | `routing_decision jsonb` (explanation, rejected candidates) |
| Metadata | `metadata jsonb` (client tags, ≤ 4 KB), `created_at` |

Indexes:
- `(organization_id, created_at DESC)`
- `(project_id, created_at DESC)`
- `(organization_id, final_model_id, created_at)`
- `(organization_id, status, created_at)`
- `(client_request_id)` where not null
- BRIN on `created_at`

Requests rejected before any provider call (validation passed, but routing or idempotency
failed) are logged too, with `status='error'` and the error code. Prompt and response text is
never stored in `requests`.

**request_attempts**: `id`, `request_id FK`, `organization_id`, `attempt_no`, `provider`,
`model_id`, `outcome CHECK IN ('success','error','skipped_circuit_open','skipped_budget')`,
`error_kind`, `http_status`, `latency_ms`, `retry_delay_ms`, `possibly_billed bool`,
`started_at`.
- Index on `(request_id)`.

**request_payloads** (migration 0007; opt-in per organization or project; purged by retention):
`request_id PK FK ON DELETE CASCADE`, `organization_id`, `request_body jsonb` (redacted,
strings truncated at 32,000 characters), `response_body jsonb`, `expires_at`, `created_at`.
- Indexes on `(expires_at)` and `(organization_id)`.

**usage_records**: `id`, `request_id FK`, `attempt_id FK NULL`, `organization_id`, `project_id`,
`api_key_id`, `provider`, `model_id FK`, `source` (gateway, evaluation), `input_tokens`,
`output_tokens`, `cached_input_tokens`, `cache_write_tokens`, `total_tokens` (generated column),
`usage_source CHECK IN ('provider','estimated')`, `pricing_id FK model_pricing`, `cost_usd`,
`original_cost_usd NULL`, `recalculated_at NULL`, `currency`, `created_at`.
- Indexes on `(organization_id, created_at)`, `(organization_id, project_id, created_at)` and
  `(model_id, created_at)`.
- Failed attempts that a provider still billed (reported usage on error, or `possibly_billed`)
  produce usage rows too, so spend is not under-counted.

**request_feedback** (migration 0006, implemented): `request_id PK FK requests CASCADE`,
`organization_id`, `project_id`, `score numeric(4,3) NULL` (0–1), `label NULL`, `comment NULL`
(≤ 2,048 chars), timestamps.
- `CHECK(score IS NOT NULL OR label IS NOT NULL)`. One row per request; a later submission
  replaces it.

**requests.prompt_version_id** (migration 0006): `FK prompt_versions SET NULL`, with a partial
index `WHERE prompt_version_id IS NOT NULL`.

### 3.6 Prompts (migration 0006, implemented)

**prompts**: `id`, `organization_id`, `project_id FK CASCADE`, `name`, `description`,
`tags varchar[]`, `archived_at` (soft archive: hidden from listings; existing versions keep
working), timestamps.
- `UNIQUE(project_id, name)`.

**prompt_versions**: `id`, `organization_id`, `prompt_id FK CASCADE`, `version int`, `template
jsonb` (message list), `variables jsonb` (JSON Schema of the variables), `default_model`,
`default_params jsonb`, `status CHECK IN ('draft','published','archived')`, `published_at`,
`changelog`, `created_by`, timestamps.
- `UNIQUE(prompt_id, version)`.
- `CHECK((status = 'draft') = (published_at IS NULL))`.
- The `prompt_versions_immutable` trigger (function `mm_prompt_version_guard()`) rejects, once
  `published_at` is set, any UPDATE of `template`, `variables`, `default_model`,
  `default_params`, `version`, `prompt_id` or `published_at`. Only status changes
  (published ⇄ archived) remain possible.

**prompt_labels**: `prompt_id FK CASCADE`, `label`, `organization_id`, `prompt_version_id FK`,
`updated_by`, `updated_at`.
- `PK(prompt_id, label)`.

**Foreign keys to versions use NO ACTION, not RESTRICT.** This applies to
`prompt_labels.prompt_version_id`, `experiment_variants.prompt_version_id`,
`evaluation_run_targets.prompt_version_id` and `evaluation_runs.dataset_version_id` (changed
from RESTRICT in 0006).
- A referenced version still cannot be deleted on its own.
- NO ACTION is checked at the end of the statement. A project or organization delete, which
  cascades to both the version and the rows referencing it, therefore succeeds. RESTRICT is
  checked immediately and can fail inside such a cascade.

### 3.7 Evaluation (migration 0005, implemented)

**evaluation_datasets**: `id`, `organization_id`, `project_id FK CASCADE`, `name`, `description`,
`task_type`, timestamps.
- `UNIQUE(project_id, name)`.

**evaluation_dataset_versions**: `id`, `organization_id`, `dataset_id FK CASCADE`, `version int`,
`case_count`, `content_hash bytea(32)` (SHA-256 of the canonical JSON of the cases), `notes`,
`created_by FK users SET NULL`, timestamps.
- `UNIQUE(dataset_id, version)`; `CHECK(version >= 1 AND case_count >= 0)`.
- **Immutable**: a `BEFORE UPDATE` trigger (`mm_reject_update()`) rejects every update. Edits
  create a new version; deleting the dataset cascades.

**evaluation_cases**: `id`, `organization_id`, `dataset_version_id FK CASCADE`, `ordinal int`,
`external_id`, `input jsonb` (`{messages}` or `{prompt}`), `reference jsonb NULL` (any JSON value),
`metadata jsonb`.
- `UNIQUE(dataset_version_id, ordinal)`. The same immutability trigger applies.

**evaluation_runs**: `id`, `organization_id`, `project_id FK CASCADE`, `dataset_version_id FK
RESTRICT` (a version with runs cannot be deleted on its own), `name`, `status CHECK IN
('queued','running','completed','failed','cancelled')`, `config jsonb` (metrics, repetitions,
concurrency, max_cost_usd, judge rubric), `total_pairs`, `summary jsonb` (final report, written
when the run ends), `limitations jsonb`, `error jsonb`, `cost_usd numeric(18,9)` (target plus
judge spend), `cancel_requested bool`, `started_at`, `finished_at`, `created_by`, timestamps.
- Index on `(project_id, created_at)` for listing.

**evaluation_run_targets**: `id`, `organization_id`, `run_id FK CASCADE`, `label`, `ordinal`,
`model` (model ref, bare name or policy alias), `prompt_version_id NULL` (FK added with prompts
in Phase 7), `params jsonb`.
- `UNIQUE(run_id, label)`.

**evaluation_results**: `id`, `organization_id`, `run_id FK CASCADE`, `target_id FK CASCADE`,
`case_id FK CASCADE`, `repetition int`, `request_id` (no FK: request rows follow their own
retention), `output jsonb`, `error jsonb`, `latency_ms`, `input_tokens`, `output_tokens`,
`cost_usd`, `scores jsonb` (`{metric: {value, passed, details}}`), `judge jsonb` (judge model,
prompt version, rubric hash), timestamps.
- `UNIQUE(run_id, target_id, case_id, repetition)`. This constraint is what makes resume
  idempotent.

### 3.8 Experiments (migration 0006, implemented)

**experiments**: `id`, `organization_id`, `project_id FK CASCADE`, `name`, `hypothesis`,
`status CHECK IN ('draft','running','paused','completed')`, `assignment_unit CHECK IN
('request','end_user','api_key')`, `match_model NULL`, `match_prompt NULL` (at least one set),
`match_key` (canonical form of the match), `primary_metric CHECK IN
('error_rate','latency_ms','cost_usd','feedback_score')`, `min_samples_per_variant` (default
200), `alpha numeric(4,3)` (default 0.05), `starts_at`, `ends_at`, `started_at`,
`completed_at`, `result jsonb` (final analysis), `created_by`, timestamps.
- `UNIQUE(project_id, name)`.
- Partial unique index `uq_experiments_running_match` on `(project_id, match_key) WHERE status =
  'running'`.

**experiment_variants**: `id`, `organization_id`, `experiment_id FK CASCADE`, `name`, `ordinal`
(0 = control), `weight int` (basis points, 0–10,000, summing to 10,000), `model NULL`,
`prompt_version_id FK NULL`, `created_at`.
- `UNIQUE(experiment_id, name)`, `UNIQUE(experiment_id, ordinal)`.

**experiment_assignments**: `request_id PK FK requests CASCADE`, `organization_id`,
`experiment_id FK CASCADE`, `variant_id FK CASCADE`, `unit_id`, `bucket int`, `created_at`.
- Index on `(experiment_id, variant_id, created_at)`.
- Written in the same transaction as the request row.

### 3.9 Caching, jobs, audit

**semantic_cache_entries** (migration 0004; needs the `vector` extension, which the migration
creates): `id`, `organization_id FK CASCADE`, `project_id FK CASCADE`, `namespace bytea`
(32-byte SHA-256), `context_hash bytea`, `embedding vector(384)`, `embedding_model`,
`requested_model`, `model_id FK models CASCADE` (the model that produced the answer),
`response jsonb` (content, finish reason, model, provider, original token counts),
`source_request_id` (no FK: request rows follow their own retention), `hit_count`,
`expires_at`, `created_at`.
- Indexes: `(organization_id, namespace, context_hash)` for the equality filters, HNSW on
  `embedding vector_cosine_ops`, `(expires_at)` for the expiry sweep and `(project_id)` for
  project purges.
- The query text itself is not stored, only its embedding and the response.
- The vector dimension is fixed per embedding model. Changing to a model with a different
  dimension needs a migration; rows also carry `embedding_model`, so a same-dimension model change
  simply stops matching old rows.
- Downgrading migration 0004 drops the table but leaves the `vector` extension installed.

**jobs** (migration 0005, implemented): `id`, `kind`, `payload jsonb`, `status CHECK IN
('queued','running','retry','succeeded','failed','cancelled')`, `priority` (lower runs first,
default 100), `run_after`, `attempts`, `max_attempts` (default 5), `locked_by`, `locked_until`,
`last_error`, `dedupe_key NULL`, `organization_id FK NULL CASCADE`, `finished_at`, timestamps.
- `ix_jobs_claimable`: partial index on `(priority, run_after) WHERE status IN
  ('queued','retry')`.
- `ix_jobs_running_lease`: partial index on `(locked_until) WHERE status = 'running'`, used by
  the expired-lease sweep.
- `uq_jobs_dedupe_active`: partial unique index on `dedupe_key WHERE status IN
  ('queued','retry','running')`. At most one active job per key.

**audit_logs**: `id`, `organization_id NULL`, `actor_type CHECK IN
('user','api_key','system')`, `actor_id`, `action` (e.g. `api_key.revoke`), `target_type`,
`target_id`, `changes jsonb` (redacted before/after), `ip inet`, `user_agent`, `request_id`,
`created_at`.
- Index on `(organization_id, created_at DESC)`. Append-only for tenant-scoped sessions: the
  `modelmesh_tenant` role has no UPDATE or DELETE grant. The retention job deletes expired rows
  as the owning role.

## 4. Tenant isolation strategy

- **Repository rule.** Every repository method for a tenant-owned table takes a `TenantContext` or
  an `org_id`, and a shared `scoped(select(Model), ctx)` helper applies the
  `organization_id = :org` filter. A test enumerates all tenant-owned models and asserts that each
  has an `organization_id` column. Integration tests try cross-tenant access for every admin
  endpoint.
- **Redundant `organization_id` on child rows** (attempts, results, versions) lets a scoped query
  filter without joins and allows a future move to RLS.
- **Postgres RLS** (migration 0008, implemented) as defense in depth
  ([ADR-0010](adr/0010-tenant-isolation.md)). Tenant-scoped transactions switch to the
  `modelmesh_tenant` role and set `modelmesh.org_id`, both transaction-local. Policies:
  - 25 tenant tables: `organization_id = NULLIF(current_setting('modelmesh.org_id', true), '')::uuid`
    for `USING` and `WITH CHECK`;
  - `routing_policies`, `limit_policies`, `audit_logs`, `jobs`: read own or platform (`NULL`)
    rows, write own rows only;
  - `organizations`: `id = current org`;
  - `alembic_version`: no access for the tenant role.
  Worker, platform-admin, migration and CLI paths are not RLS-scoped.

## 5. Transactions

- **Gateway finalization**: insert `requests`, `request_attempts`, `usage_records`,
  `budget_reservations`, `experiment_assignments` and `request_payloads` in **one transaction**.
- **Admin mutations**: domain change plus `audit_logs` insert in the same transaction.
- **Evaluation results**: upserted one by one (`ON CONFLICT DO NOTHING`). The run summary is
  written in the final transaction.
- **Isolation level**: Read Committed by default. Price changes use `SERIALIZABLE` to close the old
  version and insert the new one atomically, with retry on serialization failure.

## 6. Growth and retention

- `requests`, `request_attempts` and `usage_records` are append-heavy. They are designed for
  monthly **range partitioning on `created_at`**, which is not enabled initially. The migration
  path is documented: create a partitioned parent, attach the existing table as the first
  partition, and have the worker create partitions ahead of time.
- Retention, enforced hourly by the worker's `retention.purge` job (batches of 5,000 rows):
  - `request_payloads` are purged by `expires_at` (payload retention 1–365 days, default 30);
  - `requests` older than the organization's `retention_days` (31–3650) are deleted, cascading
    to attempts, usage records and payloads. **Unset by default: kept indefinitely**;
  - `audit_logs` older than `audit_retention_days` (90–3650) are deleted. **Unset by default.**
  - *(Phase 0 proposed 400- and 365-day defaults; they were dropped because silently deleting
    billing and audit history is the riskier default.)*
- Analytics read from `requests` and `usage_records` directly using the indexes above. Phase 9
  benchmarks: 30-day aggregates over 166k rows of one organization take 0.1–0.25 s; the request
  log page about 2 ms ([BENCHMARKS.md](BENCHMARKS.md)). A daily rollup table is on the
  [roadmap](ROADMAP.md) for much larger tenants.

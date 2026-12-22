// Response and request shapes of the ModelMesh admin API (docs/API_DESIGN.md). Money is a
// decimal string, never a float; timestamps are ISO 8601 strings in UTC.

export type Role = 'viewer' | 'developer' | 'admin' | 'owner'

export interface Page<T> {
  data: T[]
  next_cursor?: string | null
}

export interface ApiErrorBody {
  error: {
    message: string
    type: string
    code: string | null
    param: string | null
    request_id: string | null
  }
}

// --- auth & tenancy ---------------------------------------------------------------------------

export interface TokenResponse {
  access_token: string
  token_type?: string
  expires_in: number
}

export interface User {
  id: string
  email: string
  display_name: string | null
  is_platform_admin: boolean
  created_at: string
}

export interface Membership {
  organization_id: string
  organization_name: string
  organization_slug: string
  role: Role
}

export interface Me {
  user: User
  memberships: Membership[]
}

export interface Organization {
  id: string
  name: string
  slug: string
  settings: Record<string, unknown>
  created_at: string
  updated_at: string
  role?: Role | null
}

export interface Member {
  user_id: string
  email: string
  display_name: string | null
  role: Role
  joined_at: string
}

export interface Project {
  id: string
  organization_id: string
  name: string
  slug: string
  settings: Record<string, unknown>
  archived_at: string | null
  created_at: string
  updated_at: string
}

export type ApiKeyScope = 'chat' | 'models:read' | 'usage:read' | 'debug'

export interface ApiKey {
  id: string
  project_id: string
  name: string
  prefix: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  revoked_at: string | null
  created_at: string
}

export interface ApiKeyCreated extends ApiKey {
  key: string
}

// --- catalog & policies -----------------------------------------------------------------------

export interface Provider {
  id: string
  slug: string
  display_name: string
  enabled: boolean
  configured?: boolean
}

export interface Pricing {
  id: string
  model_id: string
  version: number
  input_per_mtok: string
  output_per_mtok: string
  cached_input_per_mtok: string
  cache_write_per_mtok: string
  currency: string
  effective_from: string
  effective_to: string | null
  source_url: string | null
  as_of: string | null
  notes: string | null
  created_at: string
}

export interface Model {
  id: string
  provider: string
  name: string
  ref: string
  provider_model_id: string
  capabilities: string[]
  context_window: number
  max_output_tokens: number
  default_max_output_tokens: number
  status: string
  metadata: Record<string, unknown>
  pricing: Pricing | null
  created_at: string
  updated_at: string
}

export type Strategy =
  | 'explicit'
  | 'priority'
  | 'lowest_cost'
  | 'lowest_latency'
  | 'availability'
  | 'capability'
  | 'weighted'

export interface RoutingPolicy {
  id: string
  organization_id: string | null
  project_id: string | null
  name: string
  description: string | null
  strategy: Strategy
  candidates: { model: string; priority?: number; weight?: number; timeout_s?: number | null }[]
  constraints: Record<string, unknown>
  fallback: Record<string, unknown>
  retry: Record<string, unknown>
  allow_client_override: boolean
  version: number
  enabled: boolean
  created_at: string
  updated_at: string
}

export interface AccessPolicy {
  allowed_providers?: string[] | null
  denied_providers?: string[]
  allowed_models?: string[] | null
  denied_models?: string[]
  allow_cross_provider_fallback?: boolean
  max_cost_per_request_usd?: string | null
  id?: string | null
  organization_id: string
  project_id?: string | null
  updated_at?: string | null
}

export interface RoutingDecision {
  policy: string
  policy_id: string | null
  strategy: string
  explanation: string
  candidates?: { model: string; priority: number; est_cost_usd?: string; score?: number }[]
  rejected?: { model: string; reason: string; detail: string | null }[]
}

// --- limits & budgets -------------------------------------------------------------------------

export type LimitScope = 'organization' | 'project' | 'api_key' | 'end_user'

export interface Limit {
  id: string
  organization_id: string | null
  scope_type: LimitScope
  scope_id: string | null
  rpm: number | null
  tpm: number | null
  max_concurrent: number | null
  daily_tokens: number | null
  monthly_tokens: number | null
  updated_at: string
}

export interface Budget {
  id: string
  organization_id: string
  name: string | null
  scope_type: 'organization' | 'project' | 'api_key'
  scope_id: string
  period: 'daily' | 'monthly' | 'total'
  limit_usd: string
  warn_thresholds: string[]
  hard_limit: boolean
  enabled: boolean
  created_at: string
  updated_at: string
}

export interface BudgetStatus {
  budget: Budget
  period_key: string
  period_start: string | null
  spent_usd: string
  reserved_usd: string | null
  remaining_usd: string
  used_ratio: string
  source: 'redis' | 'database'
  alerts: { period_key: string; threshold: string; spent_at_crossing: string; created_at: string }[]
}

// --- analytics & request log ------------------------------------------------------------------

export interface Window {
  from: string
  to: string
}

export interface Overview {
  window: Window
  requests: number
  success: number
  errors: number
  cancelled: number
  fallbacks: number
  avg_latency_ms: number | null
  p95_latency_ms: number | null
  input_tokens: number
  output_tokens: number
  cost_usd: string
  estimated_usage_requests: number
  cache_hit_rate: number | null
  model_distribution: { model_id: string; model: string | null; requests: number }[]
  provider_availability: {
    provider: string
    attempts: number
    successful: number
    success_rate: number | null
  }[]
}

export type GroupBy = 'day' | 'month' | 'model' | 'provider' | 'project' | 'api_key'

export interface UsageRow {
  bucket: string | null
  label?: string
  requests: number
  success: number
  errors: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cost_usd: string
  cost_per_success_usd: string | null
  estimated_usage_requests: number
}

export interface UsageSeries {
  window: Window
  group_by: GroupBy
  currency: string
  data: UsageRow[]
}

export interface LatencyRow {
  model_id: string
  model: string | null
  requests: number
  latency_ms: { p50: number | null; p95: number | null; p99: number | null }
  ttft_ms: { p50: number | null; p95: number | null }
  gateway_overhead_ms: { p50: number | null; p95: number | null }
}

export interface RequestSummary {
  id: string
  created_at: string
  project_id: string
  api_key_id: string | null
  endpoint: string
  requested_model: string | null
  final_provider: string | null
  final_model_id: string | null
  status: 'success' | 'error' | 'cancelled'
  http_status: number | null
  error_code: string | null
  stream: boolean
  cache_result: string | null
  attempt_count: number
  fallback_used: boolean
  latency_ms: number | null
  ttft_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  usage_source: string | null
  cost_usd: string | null
}

export interface RequestDetail extends RequestSummary {
  client_request_id: string | null
  end_user: string | null
  error_type: string | null
  gateway_overhead_ms: number | null
  cached_input_tokens: number | null
  routing_decision: Record<string, unknown> | null
  metadata: Record<string, unknown> | null
  /** True when payload logging stored this request's prompt and response. */
  payload_stored: boolean
  /** The stored payload; null for viewers or when none was stored. */
  payload: {
    request: Record<string, unknown>
    response: Record<string, unknown> | null
    expires_at: string
  } | null
  attempts: {
    attempt_no: number
    provider: string
    model_id: string | null
    outcome: string
    error_kind: string | null
    http_status: number | null
    latency_ms: number | null
    retry_delay_ms: number | null
    possibly_billed: boolean
    started_at: string
  }[]
  usage: {
    id: string
    provider: string
    input_tokens: number
    output_tokens: number
    cached_input_tokens: number | null
    usage_source: string
    cost_usd: string | null
  }[]
}

export interface AuditEntry {
  id: string
  created_at: string
  actor_type: 'user' | 'api_key' | 'system'
  actor_id: string | null
  actor_email: string | null
  action: string
  target_type: string | null
  target_id: string | null
  changes: Record<string, unknown> | null
  request_id: string | null
}

// --- system health ----------------------------------------------------------------------------

export interface SystemHealth {
  status: 'ready' | 'degraded' | 'not_ready'
  checks: Record<string, { status: string; [k: string]: unknown }>
  models: {
    ref: string
    model_id: string
    provider: string
    status: string
    provider_enabled: boolean
    provider_configured: boolean
    circuit: 'closed' | 'open' | 'half_open'
    window_minutes: number
    calls: number
    errors: number
    success_rate: number | null
    latency_p50_ms: number | null
    latency_p95_ms: number | null
    latency_samples: number
  }[]
  jobs: {
    queued: number
    retry: number
    running: number
    oldest_due_age_s: number | null
    last_24h: { succeeded: number; failed: number; cancelled: number }
    by_kind: { kind: string; succeeded: number; failed: number; last_finished_at: string | null }[]
    recent_failures:
      | { id: string; kind: string; attempts: number; finished_at: string | null; last_error: string | null }[]
      | null
  }
}

// --- evaluation -------------------------------------------------------------------------------

export interface Dataset {
  id: string
  project_id: string
  name: string
  description: string | null
  task_type: string | null
  created_at: string
  updated_at: string
  latest_version?: number | null
}

export interface DatasetVersion {
  id: string
  dataset_id: string
  version: number
  case_count: number
  content_hash: string
  notes: string | null
  created_by: string | null
  created_at: string
}

export interface DatasetDetail extends Dataset {
  versions?: DatasetVersion[]
}

export interface EvalCase {
  id: string
  ordinal: number
  external_id: string | null
  input: Record<string, unknown>
  reference: unknown
  metadata: Record<string, unknown>
}

export interface EvalMetricInfo {
  name: string
  kind: string
  model_graded: boolean
  description?: string
  [k: string]: unknown
}

export interface EvalRun {
  id: string
  project_id: string
  dataset_version_id: string
  name: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  config: Record<string, unknown>
  total_pairs: number
  completed_pairs?: number
  cost_usd: string
  limitations: Record<string, unknown>
  error: Record<string, unknown> | null
  cancel_requested: boolean
  started_at: string | null
  finished_at: string | null
  created_by: string | null
  created_at: string
  targets?: { id: string; label: string; model: string; params: Record<string, unknown>; prompt_version_id?: string | null }[]
}

export interface EvalResult {
  id: string
  target_id: string
  case_id: string
  repetition: number
  request_id: string | null
  output: Record<string, unknown> | null
  error: Record<string, unknown> | null
  latency_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  cost_usd: string | null
  scores: Record<string, { value?: number | null; passed?: boolean | null; [k: string]: unknown }>
  judge: Record<string, unknown> | null
  created_at: string
}

export interface Described {
  n: number
  mean: number | null
  std: number | null
  ci95: [number, number] | null
}

export interface ReportTarget {
  target_id: string
  label: string
  model: string
  providers: string[]
  results: number
  errors: number
  failure_rate: number | null
  latency_ms: { p50: number | null; p95: number | null; mean: number | null }
  tokens: { input: number; output: number }
  estimated_usage_results: number
  cost_usd: string
  cost_per_success_usd: string | null
  judge_cost_usd: string
  metrics: Record<
    string,
    Described & {
      kind: string
      model_graded: boolean
      unscored: number
      errors_excluded: number
      pass_rate?: number
      pass_ci95?: [number, number] | null
    }
  >
}

export type EvalVerdict = 'a_better' | 'b_better' | 'no_significant_difference' | 'insufficient_data'

export interface ReportComparison {
  metric: string
  a: string
  b: string
  kind: string
  n_paired: number
  verdict: EvalVerdict
  test: string
  only_a_passed?: number
  only_b_passed?: number
  p_value?: number
  mean_diff?: number | null
  ci95?: [number, number] | null
}

export interface EvalReport {
  generated_at: string
  status: string
  cases: number
  repetitions: number
  results: number
  targets: ReportTarget[]
  comparisons: ReportComparison[]
  limitations: Record<string, unknown>
  methodology: Record<string, unknown>
}

// --- prompts ----------------------------------------------------------------------------------

export interface TemplateMessage {
  role: 'system' | 'developer' | 'user' | 'assistant'
  content: string
}

export interface Prompt {
  id: string
  project_id: string
  name: string
  description: string | null
  tags: string[]
  archived_at: string | null
  created_at: string
  updated_at: string
  latest_version?: number | null
  labels?: Record<string, number>
}

export interface PromptVersion {
  id: string
  prompt_id: string
  version: number
  status: 'draft' | 'published' | 'archived'
  template: TemplateMessage[]
  variables: Record<string, unknown>
  default_model: string | null
  default_params: Record<string, unknown>
  changelog: string | null
  published_at: string | null
  created_by: string | null
  created_at: string
}

export interface PromptLabel {
  label: string
  version: number
  prompt_version_id: string
  updated_at: string
}

export interface PromptTestResult {
  request_id: string
  prompt_version_id: string
  model: string
  provider: string
  content: string
  finish_reason: string | null
  usage: Record<string, unknown>
  cost_usd: string | null
  latency_ms: number
}

// --- experiments ------------------------------------------------------------------------------

export type ExperimentMetric = 'error_rate' | 'latency_ms' | 'cost_usd' | 'feedback_score'

export interface Variant {
  id: string
  name: string
  ordinal: number
  weight: number
  model: string | null
  prompt_version_id: string | null
  prompt_version?: number | null
}

export interface Experiment {
  id: string
  project_id: string
  name: string
  hypothesis: string | null
  status: 'draft' | 'running' | 'paused' | 'completed'
  assignment_unit: 'request' | 'end_user' | 'api_key'
  match: { model?: string | null; prompt?: string | null }
  primary_metric: ExperimentMetric
  min_samples_per_variant: number
  alpha: number
  starts_at: string | null
  ends_at: string | null
  started_at: string | null
  completed_at: string | null
  variants: Variant[]
  created_at: string
  updated_at: string
}

export type ExperimentVerdict =
  | 'variant_better'
  | 'control_better'
  | 'no_significant_difference'
  | 'insufficient_data'

export interface ExperimentComparisonMetric {
  n: [number, number]
  diff: number | null
  ci: [number, number] | null
  p_value?: number | null
  verdict: ExperimentVerdict
}

export interface ExperimentAnalysis {
  primary_metric: ExperimentMetric
  alpha: number
  alpha_per_comparison: number
  min_samples_per_variant: number
  status: 'winner' | 'no_significant_difference' | 'inconclusive' | 'insufficient_data'
  winner: string | null
  variants: {
    name: string
    ordinal: number
    weight: number
    model: string | null
    prompt_version_id: string | null
    n: number
    errors: number
    error_rate: number | null
    error_rate_ci95: [number, number] | null
    latency_ms: Described & { p50: number | null; p95: number | null }
    cost_usd: Described & { total: number }
    feedback_score: Described
  }[]
  comparisons: {
    control: string
    variant: string
    metrics: Record<ExperimentMetric, ExperimentComparisonMetric>
  }[]
  limitations: { code: string; detail: string }[]
}

export interface ExperimentResults {
  experiment_id: string
  status: string
  final: boolean
  result: ExperimentAnalysis
}

# Evaluation Engine

Status: **implemented (Phase 6)**. Prompt-version targets are planned for Phase 7, and the
dashboard pages for Phase 8. Code: `backend/app/evaluation/`, `backend/app/workers/`.

The evaluation engine runs a fixed dataset against one or more targets (models or routing
policies), scores every answer, and writes a report with confidence intervals and pairwise
comparisons. It runs in the background worker, separately from the gateway's HTTP requests.
Its model calls still go through the gateway's routing, reliability, budget and accounting
code, so evaluation spend is visible and limited like any other spend.

## 1. Concepts

| Term | Meaning |
|---|---|
| Dataset | A named collection in a project, for example "support-faq". |
| Dataset version | An immutable snapshot of cases. Changing cases creates version N+1. A database trigger rejects updates. |
| Case | `input` (a `messages` list, a `prompt` shorthand for a single user message, or `variables` for prompt targets, optionally with `messages`), an optional `reference` (expected answer) and `metadata`. |
| Target | A label, a model (a model ref, a bare name, or a routing-policy alias), and generation params (`temperature`, `top_p`, `max_tokens`, `stop`, `seed`, `response_format`). Optionally a managed `prompt` (`{name, version \| label}`, see [Prompts and experiments](PROMPTS_AND_EXPERIMENTS.md)): every case's `variables` are rendered into it. A label is pinned to a version when the run is created; the model defaults to the version's `default_model`. |
| Run | One dataset version × targets × repetitions, scored by a set of metrics. |
| Pair | One (case, target, repetition). Each pair produces exactly one result row. |

## 2. Pipeline

```mermaid
flowchart LR
    API["POST eval-runs<br/>(validate + enqueue,<br/>one transaction)"] --> JOB[("jobs<br/>evaluation.run")]
    JOB --> W["Worker claims job<br/>(SKIP LOCKED, leased)"]
    W --> PAIRS["Missing pairs only<br/>(resume)"]
    PAIRS --> EXEC["N concurrent workers<br/>ChatCompletionService<br/>source=evaluation"]
    EXEC --> SCORE["Metrics<br/>(judge = second call)"]
    SCORE --> RES[("evaluation_results<br/>UNIQUE per pair")]
    RES --> REP["Report<br/>aggregates, CIs,<br/>paired tests, limitations"]
```

1. **Create** (`POST /admin/v1/orgs/{org}/projects/{project}/eval-runs`, Developer role).
   - Every target and the judge model are dry-routed for the project, so an unknown model, a
     model the access policy blocks, or a missing capability fails the request with 400.
   - Metric configs are validated against their schemas.
   - The run, its targets and an `evaluation.run` job are written in one transaction.
2. **Execute.** A worker claims the job and runs the missing pairs with bounded concurrency
   (`concurrency`, 1–32, default 4). Each call:
   - goes through `ChatCompletionService.complete` with `source="evaluation"`;
   - gets routing, retries, circuit breakers, fallback and the hard-budget reservation;
   - skips rate limits (the run's concurrency bounds it) and the response cache (an evaluation
     must observe the model, not a stored answer);
   - is logged in `requests` with `source = 'evaluation'`, and its usage records count toward
     cost analytics and budgets.
3. **Score.** Every successful output is scored by each metric. Errors are stored with the
   result and are not scored.
4. **Finish.** The report is computed from the stored results and saved on the run.

**Stopping early.** The run stops, keeping the results already written, when:

| Cause | Run status | `error.code` |
|---|---|---|
| A user cancels (checked every 2 s) | `cancelled` | `cancelled` |
| Target and judge spend reaches `max_cost_usd` | `cancelled` | `cost_cap_reached` |
| A hard budget refuses a call | `cancelled` | `budget_exceeded` |

The report records the reason under `limitations.incomplete`.

**Resuming after a crash.** The result table is unique on `(run, target, case, repetition)`,
and the executor only runs pairs that have no result yet. If a worker crashes or loses its
lease, the job is retried (up to 3 attempts) and continues where it stopped. If the last
attempt fails, the run is marked `failed` rather than left `running`.

## 3. Metrics

`GET /admin/v1/orgs/{org}/metrics` lists every metric with the JSON Schema of its config.

| Metric | Kind | Needs reference | Config |
|---|---|---|---|
| `exact_match` | binary | yes | `normalize` (NFKC + case-fold + collapse whitespace, default true), `strip_punctuation` |
| `contains` | binary | yes | `case_sensitive` |
| `regex_match` | binary | no | `pattern` (≤ 500 chars, compiled at validation), `ignore_case`, `full_match` |
| `json_valid` | binary | no | `strip_code_fences` |
| `json_schema` | binary | no | `schema` (JSON Schema 2020-12, checked at validation), `strip_code_fences` |
| `numeric_tolerance` | binary | yes (number) | `abs_tol`, `rel_tol`; compares the first number in the output |
| `semantic_similarity` | continuous | yes | `threshold` (optional pass/fail); cosine similarity with the local embedding model |
| `llm_judge` | continuous (1–5) | optional | `model`, `criteria`, `anchors` (1–5), `pass_score` (default 4), `require_reference` |

- A text reference is a string, a number (compared as text) or `{"text": ...}`.
- When a metric cannot score an output, the value is `null` with a reason in
  `details.unscored`. Reasons include no usable reference, the embedder not ready, or a judge
  reply that could not be parsed. Unscored values are left out of the aggregates and counted
  separately.
- Outputs longer than 50,000 characters are truncated before regex and JSON scoring.
- **Adding a metric:** subclass `Metric` in `app/evaluation/metrics.py`, declare a pydantic
  `Config`, implement `score()`, and decorate the class with `@register`.

### LLM-as-a-judge

- The prompt (`judge-v1`, `app/evaluation/judge.py`) shows the conversation, the reference (if
  any) and the answer, each inside a tag.
  - `<` and `>` in those values are escaped, so content cannot close a tag. The system prompt
    tells the judge to treat the tagged text as data.
  - The judge must reply `{"score": 1-5, "rationale": "..."}`. The parser accepts a code fence
    or surrounding prose, and rejects anything else (recorded as `parse_error`).
- Judge calls run at temperature 0 with a 400-token cap. They are billed and logged like target
  calls, and their cost counts toward `max_cost_usd`.
- Each result stores `judge_model`, `judge_provider`, `prompt_version`, `rubric_hash` (SHA-256
  of criteria, anchors, pass score and prompt version), `reference_used`, the rationale and the
  judge request id.
- Reports label judge scores `model_graded` and list these limitations when they apply:
  - `self_preference_risk`: targets from the same provider as the judge;
  - `judge_without_reference`;
  - `judge_parse_failures`.
- **Judge scores are the judge model's opinion, not ground truth.** Use a judge from a
  different provider, write specific criteria, provide references, and spot-check rationales.
- `mock/judge` is a deterministic stand-in for tests and demos. It gives 5 when the answer
  contains the reference, 1 when it doesn't, and 3 when there is no reference. It does not
  assess quality.

## 4. Statistics and report

`GET .../eval-runs/{run_id}/report` returns the report. It is stored when the run finishes,
and computed live from the results so far while the run is queued or running.

**Per target:**
- result and error counts and failure rate;
- latency p50, p95 and mean over successful results;
- input and output tokens, and results whose usage was estimated;
- target cost, judge cost, and cost per successful result.

**Per target and metric:**
- n, mean and sample standard deviation;
- a 95 % percentile-bootstrap CI of the mean (2,000 resamples, fixed seed 20261222, so the
  same results always produce the same report);
- for binary metrics, the pass rate with a Wilson 95 % interval.

**Pairwise, for every pair of targets and every metric:** pairs are matched on the same case
and repetition, and pairs where either side errored or was unscored are left out.

| Metric kind | Test |
|---|---|
| Binary | Exact McNemar test (two-sided binomial on the discordant pairs) |
| Continuous | Paired-bootstrap 95 % CI of the mean difference (a − b) |

**Verdict:**
- `insufficient_data` when there are fewer than 30 paired results, however large the difference
  looks;
- otherwise `a_better` or `b_better` when p < 0.05 (binary) or the CI excludes 0 (continuous);
- otherwise `no_significant_difference`.

**Not corrected:** there is no adjustment for multiple comparisons. The report flags this
(`limitations.multiple_comparisons`) when a run has more than two targets or more than one
metric.

**Error bias:** errored results count toward the failure rate but not toward metric means. A
target that fails often can therefore show a good mean over the answers it did give. Always
read `failure_rate` next to the metrics.

## 5. API summary

All paths are under `/admin/v1/orgs/{org_id}`. Reads need the Viewer role, writes Developer.

| Method & path | Purpose |
|---|---|
| `GET /metrics` | Metric catalog and config schemas |
| `GET/POST /projects/{pid}/datasets` | List (with latest version) and create datasets |
| `GET /projects/{pid}/datasets/{id}` | Dataset with its versions |
| `POST /projects/{pid}/datasets/{id}/versions` | New immutable version: `{cases: [...], notes?}`; up to 10,000 cases; 409 if identical to the latest |
| `GET /projects/{pid}/datasets/{id}/versions/{v}/cases` | Cases, paginated by ordinal |
| `GET/POST /projects/{pid}/eval-runs` | List and create runs |
| `GET /projects/{pid}/eval-runs/{id}` | Status, progress (`completed_pairs` / `total_pairs`), cost, targets |
| `POST /projects/{pid}/eval-runs/{id}/cancel` | Cancel; a queued run stops at once, a running one within about 2 s |
| `GET /projects/{pid}/eval-runs/{id}/results` | Per-pair results (`target_id`, `failed_only` filters) |
| `GET /projects/{pid}/eval-runs/{id}/report` | Report (§4) |

Example run request:

```json
{
  "name": "faq: haiku vs flash",
  "dataset_id": "0193...",
  "targets": [
    {"label": "haiku", "model": "anthropic/claude-haiku-5-5", "params": {"temperature": 0}},
    {"label": "flash", "model": "gemini/gemini-3.8-flash", "params": {"temperature": 0}}
  ],
  "metrics": [
    {"name": "contains"},
    {"name": "llm_judge", "config": {"model": "openai/gpt-5.4-mini",
                                      "criteria": "Is the answer correct and complete?"}}
  ],
  "repetitions": 1,
  "concurrency": 4,
  "max_cost_usd": "2.00"
}
```

Comparing two prompt versions on the same model:

```json
{
  "name": "summarizer v3 vs v4",
  "dataset_id": "0193...",
  "targets": [
    {"label": "v3", "prompt": {"name": "summarizer", "version": 3}},
    {"label": "v4", "prompt": {"name": "summarizer", "version": 4}}
  ],
  "metrics": [{"name": "llm_judge", "config": {"model": "mock/judge", "criteria": "Faithful?"}}]
}
```

with cases such as `{"input": {"variables": {"text": "..."}}, "reference": "..."}`. A run whose
cases contain only variables is refused unless every target has a prompt.

Real-provider runs need configured provider keys and cost money. The test suite only uses
mock models.

## 6. Operations

- **Worker:** `python -m app.cli worker`, or the `worker` service in Docker Compose.
  - Settings: `WORKER_CONCURRENCY` (jobs at once, default 2), `JOB_LEASE_S` (60),
    `WORKER_POLL_INTERVAL_S` (1), `WORKER_METRICS_PORT` (9101, 0 = off).
  - `--once` runs a single job and exits.
- **Recurring jobs** are scheduled by every worker without a leader, using a dedupe key. A job
  of a kind is enqueued only if none is pending or running and none finished within its
  interval: `budget.reap` (30 s), `budget.reconcile` (5 min), `cache.purge_expired` (10 min),
  `experiments.complete_expired` (60 s).
  In Compose the API's in-process maintenance loop is turned off.
- **Metrics:** `mm_jobs_processed_total{kind,outcome}`, `mm_job_duration_seconds{kind}`,
  `mm_eval_results_total{outcome}`. These are served by the worker's own metrics port, not by
  the API's `/metrics`.

## 7. Known limitations

- Regular expressions come from the run's author (a Developer in the same organization). Python
  `re` has no timeout, so a pathological pattern can tie up a worker. Outputs are capped at
  50,000 characters before matching.
- Statistics assume pairs are independent. Repetitions of the same case are treated as separate
  pairs, which overstates certainty when outputs are nearly deterministic. Prefer more cases to
  more repetitions.
- Tool calling, multimodal metrics and human review are not implemented.
- The report is recomputed on every request while a run is in progress. That is fine up to tens
  of thousands of results; above that, rely on the stored summary once the run finishes.

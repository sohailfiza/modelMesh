# Prompts and Experiments

> Status: **implemented** (Phase 7). Design details: [LLD §10–11](LLD.md#10-prompts). API
> reference: [API_DESIGN §5](API_DESIGN.md#prompts-implemented-phase-7).

ModelMesh manages prompt templates as immutable, labelled versions, and runs A/B experiments
on live gateway traffic. Both work with the [evaluation engine](EVALUATION_ENGINE.md) for
offline comparison.

```mermaid
flowchart LR
    subgraph Prompts
        D[draft v3] -->|publish| P[published v3]
        P -->|label production| L((production))
        L -.->|rollback: move label| P2[published v2]
    end
    subgraph Gateway request
        R[modelmesh.prompt] --> E{running experiment<br/>matches?}
        E -->|no| RENDER[render labelled version]
        E -->|yes: hash unit to bucket| V[variant: model and/or prompt version]
        V --> RENDER
        RENDER --> ROUTE[route, execute, log + assignment]
    end
    L --> R
```

## 1. Prompts

### Writing a version

```http
POST /admin/v1/orgs/{org}/projects/{pid}/prompts/{id}/versions
{
  "template": [
    {"role": "system", "content": "You summarize support tickets."},
    {"role": "user", "content": "Summarize in {{ style }} style:\n\n{{ ticket }}"}
  ],
  "variables": {
    "type": "object",
    "properties": {
      "ticket": {"type": "string", "maxLength": 20000},
      "style": {"type": "string", "enum": ["brief", "detailed"], "default": "brief"}
    },
    "required": ["ticket"]
  },
  "default_model": "fast",
  "default_params": {"temperature": 0, "max_tokens": 300},
  "changelog": "Shorter system prompt"
}
```

- Placeholders are `{{ name }}` and nothing else ([ADR-0011](adr/0011-logic-free-prompt-templates.md)):
  no conditionals, loops, filters or attribute access.
- Every placeholder must be declared in `variables.properties`.
- Values are validated against the schema, and non-string values are inserted as JSON.
- A value that itself contains `{{ ... }}` is inserted literally, never expanded.
- A version is a **draft** until published, and drafts can be edited with `PATCH`. Publishing
  makes it immutable; the database rejects later changes.
- Archive published versions you no longer want offered. A version a label points at cannot be
  archived.

### Releasing and rolling back

Labels are movable pointers to published versions. Every move is written to the audit log with
the old and new version.

```http
POST .../prompts/{id}/versions/4/publish   {"label": "staging"}
PUT  .../prompts/{id}/labels/production    {"version": 4}     # release
PUT  .../prompts/{id}/labels/production    {"version": 3}     # rollback
```

The API process that moves a label applies it immediately. Other processes pick it up within
`PROMPT_CACHE_TTL_S` (5 s by default).

### Using a prompt from an application

```json
POST /v1/chat/completions
{
  "messages": [{"role": "user", "content": "Also list action items."}],
  "modelmesh": {"prompt": {"name": "ticket-summary", "variables": {"ticket": "..."}}}
}
```

- Without `version` or `label`, the `production` label is used.
- The rendered messages come first and the request's `messages` follow.
- `model` can be omitted when the version has a default model. The version's default
  parameters apply only where the request does not set its own.
- The response includes `modelmesh.prompt` (name, version, version id) and the
  `X-ModelMesh-Prompt` header. The request log records the version id, so every production
  request can be traced to the exact prompt text.
- Different versions never share cache entries, even when their text is identical.

### Trying a version

`POST .../prompts/{id}/versions/{v}/test` with `{"variables": {...}}` runs the version once,
drafts included, and returns the output, usage, cost and latency. The call is a real request:
it is recorded with `source = prompt_test`, counts toward budgets, and costs money on real
providers. To compare versions over a dataset, use an evaluation run with prompt targets (see
[EVALUATION_ENGINE.md](EVALUATION_ENGINE.md#5-api-summary)).

## 2. Experiments

An experiment splits matching gateway traffic between variants and measures error rate,
latency, cost and user feedback per variant.

```http
POST /admin/v1/orgs/{org}/projects/{pid}/experiments
{
  "name": "ticket-summary: v4 vs v3",
  "hypothesis": "v4's shorter system prompt lowers cost without hurting feedback",
  "assignment_unit": "end_user",
  "match": {"prompt": "ticket-summary"},
  "variants": [
    {"name": "v3", "weight": 5000, "prompt_version": 3},
    {"name": "v4", "weight": 5000, "prompt_version": 4}
  ],
  "primary_metric": "cost_usd",
  "min_samples_per_variant": 500,
  "ends_at": "2027-01-15T00:00:00Z"
}
```

Then `POST .../experiments/{id}/start`.

**Matching traffic**
- `match.model` matches the request's `model` value, for example an alias such as `default`.
  `match.prompt` matches requests that use that managed prompt. Give one or both.
- Only one experiment can run per match. A request is enrolled in at most one experiment; when
  several match, the most specific one wins.

**Variants**
- Each variant can set a `model` (route elsewhere) and/or a `prompt_version` of the matched
  prompt. A variant with neither keeps the request as sent.
- The first variant is the **control**. Weights are basis points and must sum to 10,000.
- Variants are fixed once the experiment has started.

**Assignment**
- Assignment is a hash of the experiment id and the unit, so a unit always gets the same
  variant.
- With `assignment_unit: end_user`, requests must send `user`; requests without it are not
  enrolled. `api_key` uses the key, and `request` assigns each request independently.
- Every enrolled request records its assignment (variant, unit, bucket) next to the request log
  row. The response carries `modelmesh.experiment` and `X-ModelMesh-Experiment`.

**Cache**
- Enrolled requests never use the response cache, so latency and cost reflect the variant.

**Feedback**
- `POST /v1/feedback {"request_id": "...", "score": 0.8}` attaches a 0–1 score (and/or a label)
  to a request. This is the `feedback_score` metric.

### Reading results

`GET .../experiments/{id}/results` returns, per variant:
- the sample size;
- the error rate with a Wilson interval;
- latency (mean, p50, p95);
- cost;
- feedback.

It also compares each variant with the control on every metric:

| Metric | Test |
|---|---|
| error rate | two-proportion z-test |
| latency, cost, feedback | bootstrap confidence interval of the difference in means |

**When a winner is named.** `status` and `winner` refer to the **primary metric** only. A
winner is named only when:
- every variant has at least `min_samples_per_variant` values for that metric, and
- the difference is significant at `alpha`. With more than one challenger, alpha is divided by
  the number of comparisons (Bonferroni).

Otherwise the status is `insufficient_data`, `no_significant_difference` or `inconclusive`.

**Interim results.** Results are interim (`final: false`) until the experiment is completed.
Stopping as soon as a result looks significant inflates false positives, so choose the sample
size up front and complete the experiment, or let `ends_at` complete it.

### What experiments do not do

- No sequential-testing correction: interim results are flagged, not adjusted.
- No automatic promotion of the winner. Moving the `production` label, or changing a routing
  policy, is a deliberate action.
- Quality is measured only through feedback scores. For model-graded or reference-based
  quality, evaluate the variants offline with an evaluation run.
- Latency and cost come from live traffic. Provider-side variation over time affects both
  variants, because they run concurrently, but not perfectly equally.

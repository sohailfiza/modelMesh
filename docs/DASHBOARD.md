# Admin Dashboard

Status: implemented in Phase 8. Code: `frontend/`. Status of each page and what was verified:
[IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md#phase-8-admin-dashboard).

The dashboard is a single-page React app that talks only to the admin API (`/admin/v1`). It holds
no business logic: every figure on screen comes from an API response, and every permission is
enforced by the API. The dashboard hides controls a role cannot use, but only for convenience.

## Stack

| Concern | Choice |
|---|---|
| Build and dev server | Vite 8, TypeScript (strict, `noUncheckedIndexedAccess`) |
| UI | React 19, Tailwind CSS 4 (CSS variables for every color) |
| Data fetching | TanStack Query 5 (15 s stale time, no retry on 4xx, keeps the previous data while refetching) |
| Routing | React Router 7, pages lazy-loaded |
| Charts | Recharts 3, wrapped in `src/features/charts/` |
| Tests | Vitest + jsdom + Testing Library; `fetch` is mocked |
| Lint | oxlint |
| Serving | nginx (unprivileged image), same origin as the API |

```mermaid
flowchart LR
  B[Browser] -->|"/ , /assets"| N[nginx :8080]
  B -->|"/admin/*, /v1/*, /health, /ready"| N
  N -->|static files| D[(dist/)]
  N -->|proxy| A[API :8000]
  A --> PG[(Postgres)]
  A --> R[(Redis)]
```

## Same-origin serving

The browser loads the app and calls the API from the same origin, so no CORS configuration is
needed and the refresh cookie can be `SameSite=Strict`.

- **Development:** Vite proxies `/admin`, `/v1`, `/health` and `/ready` to `MODELMESH_API_URL`
  (default `http://localhost:8000`).
- **Container:** nginx (`frontend/nginx/default.conf.template`) proxies the same prefixes to
  `API_UPSTREAM` (default `api:8000`). Response buffering is off for API paths so streamed
  completions pass through. `/metrics` is **not** proxied; Prometheus should scrape the API
  directly.
- nginx sets a strict Content Security Policy (`default-src 'self'`, no inline or third-party scripts; inline styles are allowed for chart rendering;
  `frame-ancestors 'none'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: no-referrer`. Hashed assets are cached for a year; `index.html` is
  `no-cache`, so a deploy takes effect on the next load.
- Because `/health` is an API path, dashboard routes avoid proxied prefixes: the health page is
  `/system-health`. A test checks this for every navigation entry.

## Sessions

```mermaid
sequenceDiagram
  participant UI as Dashboard
  participant API
  UI->>API: POST /admin/v1/auth/login {email, password}
  API-->>UI: {access_token} + Set-Cookie mm_refresh (HttpOnly, SameSite=Strict, path /admin/v1/auth)
  UI->>API: GET ... Authorization: Bearer access_token
  API-->>UI: 401 (token expired)
  UI->>API: POST /admin/v1/auth/refresh (cookie)
  API-->>UI: {access_token} + rotated cookie
  UI->>API: retry the original request once
```

- The access token is kept **only in memory**, never in `localStorage`, so a script injected into
  the page cannot read a long-lived credential. The refresh token is in an HttpOnly cookie that
  JavaScript cannot read.
- On load, the app calls `/auth/refresh`; if the cookie is valid the session resumes without a
  sign-in.
- Concurrent requests that receive 401 share one refresh call. Refresh tokens rotate and reuse
  revokes the family, so parallel refreshes would otherwise sign the user out.
- If the refresh fails, the query cache is cleared and the sign-in page is shown.
- Over plain HTTP (local Compose) the API must be started with `REFRESH_COOKIE_SECURE=false`; in
  any deployment behind TLS leave it `true`.

## Organization and filters

- The organization picker in the sidebar sets the tenant for every organization-scoped page; the
  choice is remembered in `localStorage` (`modelmesh.org`). Platform admins see every
  organization. Pages that are global (organizations, providers, model registry, system health,
  settings) do not need one.
- Analytics pages share one filter row above the content: date range (24 h, 7 d, 30 d, 90 d or a
  custom range of UTC days, inclusive), project, provider and model. Filters live in the URL
  query string, so a filtered view can be bookmarked or shared, and the sidebar links carry them
  between pages. The window is resolved when the query runs, so "last 24 hours" moves with time.
- Project-scoped pages (API keys, datasets, runs, comparisons, experiments, prompts) have a
  project picker and select the first project by default.

## Charts and figures

The chart conventions follow a validated reference palette:

- One y-axis per chart. Two measures of different scale are two charts.
- Categorical colors are assigned in a fixed order (three slots) and follow the entity, not its
  rank. A fourth or later series folds into "Other".
- Bars are at most 24 px wide with 4 px rounded ends at the data end; lines are 2 px; stacked
  segments are separated by a 2 px surface-colored gap.
- A legend appears only for two or more series. Values and labels use text colors, never the
  series color.
- Status (circuit state, budget level, run status) always shows an icon and a label, never color
  alone. Status colors are reserved and never used as series colors.
- Every chart has a **Show table** toggle with the same numbers. In light mode, the second and
  third series colors are below 3:1 contrast against the surface, and the table view is the
  required mitigation.
- Dark mode uses its own steps of the same hues (selected with the theme menu or the system
  setting), not an inverted light palette.
- Tooltips appear on hover for every bar and point. While a query refetches, the previous chart
  stays visible and dims slightly, instead of flashing a spinner.

Figures:

- A missing value renders as `—`, never as `0`. For example, the cache hit rate with no eligible
  requests, or latency with no samples.
- Spend below one cent keeps enough precision to be non-zero.
- Latency under 10 ms shows one decimal.
- p-values below 0.0001 show `<0.0001`.
- No metric on the dashboard is derived on the client beyond formatting, except cost per
  successful request (spend ÷ successful requests from the same response).

## Pages and endpoints

All paths are under `/admin/v1`; `{org}` is the selected organization, `{p}` the selected project.

| Page | Route | Endpoints | Writes need |
|---|---|---|---|
| Overview | `/` | `orgs/{org}/analytics/overview`, `analytics/usage?group_by=day`, `analytics/cost?group_by=day` | — |
| Usage analytics | `/usage` | `analytics/usage` (day, model, provider, project, api_key), `analytics/latency` | — |
| Cost analytics | `/cost` | `analytics/cost` (day, month, model, project, provider) | — |
| Request logs | `/requests` | `orgs/{org}/requests`, `requests/{id}` | — |
| Organizations | `/organizations` | `orgs`, `orgs/{org}` (PATCH, DELETE), `orgs/{org}/members` | admin; owner for delete and owner role |
| Projects | `/projects` | `orgs/{org}/projects`, `projects/{id}` (PATCH), `.../archive` | admin |
| API keys | `/api-keys` | `projects/{p}/api-keys`, `.../revoke` | developer |
| Provider configuration | `/providers` | `providers`, `providers/{id}` (PATCH) | platform admin |
| Model registry | `/models` | `models`, `models/{id}` (PATCH), `models/{id}/pricing` | platform admin |
| Routing policies | `/routing` | `orgs/{org}/routing-policies`, `access-policy`, `routing/simulate`, `routing-policies` (platform) | admin; developer to simulate |
| Budget management | `/budgets` | `orgs/{org}/budgets`, `budgets/{id}/status`, `orgs/{org}/limits` | admin |
| Evaluation datasets | `/datasets` | `projects/{p}/datasets`, `datasets/{id}`, `.../versions`, `.../cases` | developer |
| Evaluation runs | `/eval-runs`, `/eval-runs/:runId` | `projects/{p}/eval-runs`, `eval-runs/{id}`, `.../results`, `.../cancel`, `orgs/{org}/metrics` | developer |
| Model comparisons | `/comparisons` | `projects/{p}/eval-runs/{id}/report` | — |
| Experiments | `/experiments` | `projects/{p}/experiments`, `experiments/{id}`, `.../start`, `.../pause`, `.../complete`, `.../results` | developer |
| Prompt management | `/prompts` | `projects/{p}/prompts`, `.../versions`, `.../publish`, `.../archive`, `.../labels`, `.../test` | developer |
| System health | `/system-health` | `system/health` | — |
| Settings | `/settings` | `auth/me`, `auth/change-password`, `orgs/{org}`, `orgs/{org}/audit-logs` | admin for the audit log |

Complex objects (routing policies, experiments, evaluation runs, prompt versions, limits and
price versions) are created with a JSON editor prefilled with a valid example. The API validates
the body and its structured error, including the failing field, is shown under the editor. This
keeps one source of truth for validation rules, at the cost of less guided forms.

## Not in the dashboard yet

- Editing organization or project settings (cache policy, payload logging) and registering new
  models or recalculating prices: these use the admin API directly.
- Live updates by server push: pages with changing state (running evaluations, budget status,
  system health) poll every 2 to 30 seconds.
- Narrow-screen layout: the dashboard targets desktop widths.
- Verified only in headless Chromium; no screen reader or cross-browser testing yet.

## Development

See [DEVELOPMENT_GUIDE.md](DEVELOPMENT_GUIDE.md#dashboard-loop). Layout:

```
frontend/src/
  components/   UI primitives (ui.tsx), DataTable, StatTile, FilterBar, JsonEditor, Layout
  features/charts/  chart theme (reads CSS variables) and chart components with table view
  hooks/        organization context, filters, shared queries and mutations
  services/     API client (token refresh, structured errors) and auth provider
  lib/          formatting and small domain helpers
  pages/        one file per page, plus page tests
  types/        API response types
```

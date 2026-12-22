import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'

import { ORGS, mockApi, renderApp, sessionRoutes } from '../test/utils'

const WINDOW = { from: '2026-11-22T00:00:00Z', to: '2026-12-22T00:00:00Z' }

const OVERVIEW = {
  window: WINDOW,
  requests: 1250,
  success: 1200,
  errors: 40,
  cancelled: 10,
  fallbacks: 7,
  avg_latency_ms: 412.3,
  p95_latency_ms: 1180.5,
  input_tokens: 90_000,
  output_tokens: 30_000,
  cost_usd: '3.2100000000',
  estimated_usage_requests: 0,
  cache_hit_rate: null,
  model_distribution: [{ model_id: 'm1', model: 'mock/echo', requests: 1250 }],
  provider_availability: [{ provider: 'mock', attempts: 1300, successful: 1260, success_rate: 0.9692 }],
}

const DAILY = {
  window: WINDOW,
  group_by: 'day',
  currency: 'USD',
  data: [
    { bucket: '2026-12-20', requests: 600, success: 580, errors: 20, input_tokens: 1, output_tokens: 1, total_tokens: 2, cost_usd: '1.5', cost_per_success_usd: '0.0025', estimated_usage_requests: 0 },
    { bucket: '2026-12-21', requests: 650, success: 620, errors: 20, input_tokens: 1, output_tokens: 1, total_tokens: 2, cost_usd: '1.71', cost_per_success_usd: '0.0027', estimated_usage_requests: 0 },
  ],
}

describe('authentication', () => {
  it('shows sign-in without a session and enters the dashboard after login', async () => {
    let signedIn = false
    const m = mockApi({
      ...sessionRoutes(),
      'POST /admin/v1/auth/refresh': () => ({ status: 401, body: {} }),
      'POST /admin/v1/auth/login': () => {
        signedIn = true
        return { body: { access_token: 'tok-1', expires_in: 900 } }
      },
      'GET /admin/v1/orgs/org1/analytics/overview': OVERVIEW,
      'GET /admin/v1/orgs/org1/analytics/usage': DAILY,
    })
    renderApp('/')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Email'), 'owner@acme.test')
    await user.type(screen.getByLabelText('Password'), 'correct-horse-battery')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeInTheDocument()
    expect(signedIn).toBe(true)
    const login = m.calls.find((c) => c.path === '/admin/v1/auth/login')
    expect(login?.body).toEqual({ email: 'owner@acme.test', password: 'correct-horse-battery' })
    // The password never travels anywhere else.
    expect(m.calls.filter((c) => JSON.stringify(c.body ?? '').includes('correct-horse-battery'))).toHaveLength(1)
  })

  it('shows the API error on a failed login', async () => {
    mockApi({
      'POST /admin/v1/auth/refresh': () => ({ status: 401, body: {} }),
      'POST /admin/v1/auth/login': () => ({
        status: 401,
        body: { error: { message: 'Invalid email or password.', type: 'authentication_error', code: 'invalid_credentials', param: null, request_id: 'r' } },
      }),
    })
    renderApp('/')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Email'), 'x@y.test')
    await user.type(screen.getByLabelText('Password'), 'nope')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid email or password.')
  })
})

describe('overview', () => {
  it('renders figures from the API and never invents a cache rate', async () => {
    const m = mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/orgs/org1/analytics/overview': OVERVIEW,
      'GET /admin/v1/orgs/org1/analytics/usage': DAILY,
    })
    renderApp('/?range=7d')
    expect(await screen.findByText('1,250')).toBeInTheDocument()
    expect(screen.getByText('$3.21')).toBeInTheDocument()
    expect(screen.getByText('412 ms')).toBeInTheDocument()
    expect(screen.getByText('1,181 ms')).toBeInTheDocument()
    expect(screen.getByText('No cache lookups in range')).toBeInTheDocument()
    expect(screen.getByText('96.92%')).toBeInTheDocument()
    // Filters reach the API.
    const call = m.calls.find((c) => c.path.startsWith('/admin/v1/orgs/org1/analytics/overview'))!
    const params = new URL(call.path, 'http://x').searchParams
    expect(params.get('from')).toBeTruthy()
    expect(new Date(params.get('to')!).getTime() - new Date(params.get('from')!).getTime()).toBe(7 * 86_400_000)
  })

  it('offers every chart as a table', async () => {
    mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/orgs/org1/analytics/overview': OVERVIEW,
      'GET /admin/v1/orgs/org1/analytics/usage': DAILY,
    })
    renderApp('/')
    const card = (await screen.findByRole('region', { name: 'Requests per day' }))
    await userEvent.setup().click(within(card).getByRole('button', { name: 'Show table' }))
    const table = within(card).getByRole('table')
    expect(within(table).getByText('Dec 21')).toBeInTheDocument()
    expect(within(table).getByText('650')).toBeInTheDocument()
  })
})

describe('api keys', () => {
  const KEYS = {
    data: [
      { id: 'k1', project_id: 'p1', name: 'prod', prefix: 'ab12cd34', scopes: ['chat'], expires_at: null, last_used_at: null, revoked_at: null, created_at: '2026-12-01T00:00:00Z' },
    ],
    next_cursor: null,
  }

  it('shows a new key exactly once and lists only its prefix', async () => {
    const m = mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/orgs/org1/projects/p1/api-keys': KEYS,
      'POST /admin/v1/orgs/org1/projects/p1/api-keys': () => ({
        status: 201,
        body: { ...KEYS.data[0], id: 'k2', name: 'ci', key: 'mm_live_ef56gh78_SECRETSECRET' },
      }),
    })
    renderApp('/api-keys?project=p1')
    expect(await screen.findByText('mm_live_ab12cd34_…')).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New key' }))
    await user.type(screen.getByLabelText('Name'), 'ci')
    await user.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByTestId('new-key')).toHaveTextContent('mm_live_ef56gh78_SECRETSECRET')
    const post = m.calls.find((c) => c.method === 'POST' && c.path.endsWith('/api-keys'))!
    expect(post.body).toMatchObject({ name: 'ci', scopes: ['chat', 'models:read', 'usage:read'], expires_at: null })
    await user.click(screen.getByRole('button', { name: 'Done' }))
    await waitFor(() => expect(screen.queryByText(/SECRETSECRET/)).not.toBeInTheDocument())
  })

  it('hides key management from viewers', async () => {
    mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/orgs': [{ ...ORGS[0], role: 'viewer' }],
      'GET /admin/v1/orgs/org1/projects/p1/api-keys': KEYS,
    })
    renderApp('/api-keys?project=p1')
    expect(await screen.findByText('prod')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'New key' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Revoke' })).not.toBeInTheDocument()
  })
})

describe('experiments', () => {
  it('does not name a winner without enough samples', async () => {
    const exp = {
      id: 'e1', project_id: 'p1', name: 'echo vs lorem', hypothesis: null, status: 'running', assignment_unit: 'end_user',
      match: { model: 'mock/echo' }, primary_metric: 'error_rate', min_samples_per_variant: 200, alpha: 0.05,
      starts_at: null, ends_at: null, started_at: '2026-12-20T00:00:00Z', completed_at: null,
      variants: [
        { id: 'v0', name: 'control', ordinal: 0, weight: 5000, model: null, prompt_version_id: null },
        { id: 'v1', name: 'lorem', ordinal: 1, weight: 5000, model: 'mock/lorem', prompt_version_id: null },
      ],
      created_at: '2026-12-20T00:00:00Z', updated_at: '2026-12-20T00:00:00Z',
    }
    const d = { n: 0, mean: null, std: null, ci95: null }
    const variant = (name: string, ordinal: number) => ({
      name, ordinal, weight: 5000, model: null, prompt_version_id: null, n: 41, errors: 1, error_rate: 1 / 41,
      error_rate_ci95: [0.004, 0.126], latency_ms: { ...d, p50: null, p95: null }, cost_usd: { ...d, total: 0 }, feedback_score: d,
    })
    const cmp = { n: [41, 39], diff: null, ci: null, p_value: null, verdict: 'insufficient_data' }
    mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/orgs/org1/projects/p1/experiments': [exp],
      'GET /admin/v1/orgs/org1/projects/p1/experiments/e1': exp,
      'GET /admin/v1/orgs/org1/projects/p1/experiments/e1/results': {
        experiment_id: 'e1', status: 'running', final: false,
        result: {
          primary_metric: 'error_rate', alpha: 0.05, alpha_per_comparison: 0.05, min_samples_per_variant: 200,
          status: 'insufficient_data', winner: null,
          variants: [variant('control', 0), variant('lorem', 1)],
          comparisons: [{ control: 'control', variant: 'lorem', metrics: { error_rate: cmp, latency_ms: cmp, cost_usd: cmp, feedback_score: cmp } }],
          limitations: [{ code: 'interim_result', detail: 'The experiment is still running.' }],
        },
      },
    })
    renderApp('/experiments?project=p1')
    await userEvent.setup().click(await screen.findByText('echo vs lorem'))
    expect(await screen.findByText(/Not enough samples on the primary metric/)).toBeInTheDocument()
    expect(screen.queryByText(/Winner on/)).not.toBeInTheDocument()
    expect(screen.getByText(/interim result/i)).toBeInTheDocument()
  })
})

describe('system health', () => {
  it('labels circuit state in words, not color alone', async () => {
    mockApi({
      ...sessionRoutes(),
      'GET /admin/v1/system/health': {
        status: 'degraded',
        checks: { database: { status: 'ok' }, redis: { status: 'error', error: 'ConnectionError' } },
        models: [
          { ref: 'mock/flaky', model_id: 'm2', provider: 'mock', status: 'active', provider_enabled: true, provider_configured: true, circuit: 'open', window_minutes: 5, calls: 10, errors: 9, success_rate: 0.1, latency_p50_ms: null, latency_p95_ms: null, latency_samples: 0 },
        ],
        jobs: { queued: 0, retry: 0, running: 0, oldest_due_age_s: null, last_24h: { succeeded: 0, failed: 0, cancelled: 0 }, by_kind: [], recent_failures: null },
      },
    })
    renderApp('/system-health')
    expect(await screen.findByText(/Degraded/)).toBeInTheDocument()
    expect(screen.getByText('open (skipped by routing)')).toBeInTheDocument()
    expect(screen.getByText('ConnectionError')).toBeInTheDocument()
    expect(screen.queryByText('Recent job failures')).not.toBeInTheDocument()
  })
})

describe('routing', () => {
  it('keeps dashboard routes clear of the proxied API paths', async () => {
    const { NAV } = await import('../components/Layout')
    const proxied = ['/admin', '/v1', '/health', '/ready', '/metrics']
    for (const item of NAV.flatMap((g) => g.items)) {
      for (const p of proxied) expect(item.to === p || item.to.startsWith(`${p}/`)).toBe(false)
    }
  })
})

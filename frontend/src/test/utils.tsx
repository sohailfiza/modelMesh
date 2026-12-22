import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { vi } from 'vitest'

import { App } from '../App'
import { setAccessToken } from '../services/api'
import { AuthProvider } from '../services/auth'

type Handler = (req: { url: URL; method: string; body: unknown }) => { status?: number; body?: unknown } | undefined

export interface MockApi {
  calls: { method: string; path: string; body: unknown; auth: string | null }[]
  fetch: ReturnType<typeof vi.fn>
}

/**
 * Install a fetch mock routed by "METHOD /path" (query string ignored). Unmatched requests
 * return 404 in the API's error format so a missing stub fails loudly.
 */
export function mockApi(routes: Record<string, Handler | object>): MockApi {
  const calls: MockApi['calls'] = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost')
    const method = (init?.method ?? 'GET').toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    const headers = (init?.headers ?? {}) as Record<string, string>
    calls.push({ method, path: url.pathname + url.search, body, auth: headers.Authorization ?? null })
    const route = routes[`${method} ${url.pathname}`]
    const result =
      typeof route === 'function' ? (route as Handler)({ url, method, body }) : route !== undefined ? { body: route } : undefined
    if (!result) {
      return new Response(
        JSON.stringify({ error: { message: `no stub for ${method} ${url.pathname}`, type: 'not_found_error', code: 'resource_not_found', param: null, request_id: null } }),
        { status: 404, headers: { 'Content-Type': 'application/json' } },
      )
    }
    const status = result.status ?? 200
    return new Response(status === 204 ? null : JSON.stringify(result.body ?? {}), {
      status,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return { calls, fetch: fetchMock }
}

export const ME = {
  user: { id: 'u1', email: 'owner@acme.test', display_name: null, is_platform_admin: false, created_at: '2026-12-01T00:00:00Z' },
  memberships: [{ organization_id: 'org1', organization_name: 'Acme', organization_slug: 'acme', role: 'owner' }],
}
export const ORGS = [
  { id: 'org1', name: 'Acme', slug: 'acme', settings: {}, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', role: 'owner' },
]
export const PROJECTS = {
  data: [
    { id: 'p1', organization_id: 'org1', name: 'Support bot', slug: 'support-bot', settings: {}, archived_at: null, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z' },
  ],
  next_cursor: null,
}

/** Routes every signed-in page needs (session restore, me, org list, catalog). */
export function sessionRoutes(): Record<string, Handler | object> {
  return {
    'POST /admin/v1/auth/refresh': { access_token: 'tok-1', expires_in: 900 },
    'GET /admin/v1/auth/me': ME,
    'GET /admin/v1/orgs': ORGS,
    'GET /admin/v1/orgs/org1/projects': PROJECTS,
    'GET /admin/v1/providers': [{ id: 'pv1', slug: 'mock', display_name: 'Mock', enabled: true, configured: true }],
    'GET /admin/v1/models': [],
  }
}

export function renderApp(path = '/') {
  setAccessToken(null)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <AuthProvider>
          <App />
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

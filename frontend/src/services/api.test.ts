import { beforeEach, describe, expect, it, vi } from 'vitest'

import { mockApi } from '../test/utils'
import { ApiError, api, errorMessage, hasAccessToken, onSessionExpired, setAccessToken } from './api'

describe('api client', () => {
  beforeEach(() => setAccessToken(null))

  it('sends the access token and parses JSON', async () => {
    const m = mockApi({ 'GET /admin/v1/orgs': [{ id: 'o1' }] })
    setAccessToken('abc')
    await expect(api.get('/admin/v1/orgs')).resolves.toEqual([{ id: 'o1' }])
    expect(m.calls[0]!.auth).toBe('Bearer abc')
  })

  it('drops empty query parameters', async () => {
    const m = mockApi({ 'GET /admin/v1/x': {} })
    await api.get('/admin/v1/x', { a: '1', b: undefined, c: null, d: '' })
    expect(m.calls[0]!.path).toBe('/admin/v1/x?a=1')
  })

  it('refreshes once on 401 and retries with the new token', async () => {
    let n = 0
    const m = mockApi({
      'GET /admin/v1/orgs': () => (n++ === 0 ? { status: 401, body: { error: { message: 'expired', type: 'authentication_error', code: 'token_expired' } } } : { body: [] }),
      'POST /admin/v1/auth/refresh': { access_token: 'fresh', expires_in: 900 },
    })
    setAccessToken('stale')
    await api.get('/admin/v1/orgs')
    expect(m.calls.map((c) => c.method + ' ' + c.path)).toEqual([
      'GET /admin/v1/orgs',
      'POST /admin/v1/auth/refresh',
      'GET /admin/v1/orgs',
    ])
    expect(m.calls[2]!.auth).toBe('Bearer fresh')
  })

  it('shares one refresh between concurrent 401s', async () => {
    const m = mockApi({})
    // Any request without the fresh token is rejected; the refresh is slow so all three overlap.
    m.fetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/refresh')) {
        await new Promise((r) => setTimeout(r, 10))
        return new Response(JSON.stringify({ access_token: 'fresh', expires_in: 900 }), { status: 200 })
      }
      const fresh = (init?.headers as Record<string, string> | undefined)?.Authorization === 'Bearer fresh'
      return new Response(JSON.stringify(fresh ? 'ok' : {}), { status: fresh ? 200 : 401 })
    })
    setAccessToken('stale')
    await Promise.all([api.get('/admin/v1/a'), api.get('/admin/v1/b'), api.get('/admin/v1/c')])
    const refreshes = m.fetch.mock.calls.filter(([u]) => String(u).endsWith('/refresh'))
    expect(refreshes).toHaveLength(1)
  })

  it('ends the session when refresh is rejected', async () => {
    mockApi({
      'GET /admin/v1/orgs': () => ({ status: 401, body: {} }),
      'POST /admin/v1/auth/refresh': () => ({ status: 401, body: {} }),
    })
    const expired = vi.fn()
    const off = onSessionExpired(expired)
    setAccessToken('stale')
    await expect(api.get('/admin/v1/orgs')).rejects.toBeInstanceOf(ApiError)
    expect(expired).toHaveBeenCalledOnce()
    expect(hasAccessToken()).toBe(false)
    off()
  })

  it('surfaces the structured error with its parameter', async () => {
    mockApi({
      'POST /admin/v1/orgs': () => ({
        status: 409,
        body: { error: { message: 'Slug already taken.', type: 'conflict_error', code: 'slug_taken', param: 'slug', request_id: 'r1' } },
      }),
    })
    const err = await api.post('/admin/v1/orgs', { name: 'x' }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('slug_taken')
    expect((err as ApiError).requestId).toBe('r1')
    expect(errorMessage(err)).toBe('Slug already taken. (slug)')
  })

  it('maps FastAPI validation errors to a field message', async () => {
    mockApi({
      'POST /admin/v1/x': () => ({ status: 422, body: { detail: [{ loc: ['body', 'limit_usd'], msg: 'Input should be a valid decimal', type: 'decimal_parsing' }] } }),
    })
    const err = await api.post('/admin/v1/x', {}).catch((e: unknown) => e)
    expect(errorMessage(err)).toBe('Input should be a valid decimal (limit_usd)')
  })
})

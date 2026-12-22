// HTTP client for the admin API.
//
// The access token lives in memory only (never localStorage: an XSS could read it there). The
// refresh token is an HttpOnly, SameSite=Strict cookie scoped to /admin/v1/auth, so page reloads
// restore the session by calling /auth/refresh. Concurrent 401s share one refresh.

import type { ApiErrorBody, TokenResponse } from '../types/api'

export class ApiError extends Error {
  readonly status: number
  readonly type: string
  readonly code: string | null
  readonly param: string | null
  readonly requestId: string | null

  constructor(status: number, body: Partial<ApiErrorBody['error']>, fallback: string) {
    super(body.message ?? fallback)
    this.name = 'ApiError'
    this.status = status
    this.type = body.type ?? 'api_error'
    this.code = body.code ?? null
    this.param = body.param ?? null
    this.requestId = body.request_id ?? null
  }
}

type Listener = () => void

let accessToken: string | null = null
let refreshing: Promise<boolean> | null = null
const sessionListeners = new Set<Listener>()

export function setAccessToken(token: string | null): void {
  accessToken = token
}

export function hasAccessToken(): boolean {
  return accessToken !== null
}

/** Called when the session ends unexpectedly (refresh rejected). */
export function onSessionExpired(fn: Listener): () => void {
  sessionListeners.add(fn)
  return () => sessionListeners.delete(fn)
}

async function parseError(resp: Response): Promise<ApiError> {
  let body: Partial<ApiErrorBody['error']> = {}
  try {
    const json = (await resp.json()) as Partial<ApiErrorBody> & { detail?: unknown }
    if (json.error) body = json.error
    else if (Array.isArray(json.detail)) {
      // FastAPI request-validation errors
      const first = json.detail[0] as { msg?: string; loc?: unknown[] } | undefined
      body = {
        message: first?.msg ?? 'Invalid request.',
        type: 'invalid_request_error',
        param: first?.loc?.slice(1).join('.') ?? null,
      }
    }
  } catch {
    // non-JSON body (proxy error page): keep the status text
  }
  return new ApiError(resp.status, body, resp.statusText || `HTTP ${resp.status}`)
}

/** Exchange the refresh cookie for a new access token. Resolves false when there is no session. */
export function refreshSession(): Promise<boolean> {
  refreshing ??= (async () => {
    try {
      const resp = await fetch('/admin/v1/auth/refresh', {
        method: 'POST',
        credentials: 'same-origin',
      })
      if (!resp.ok) {
        accessToken = null
        return false
      }
      const tokens = (await resp.json()) as TokenResponse
      accessToken = tokens.access_token
      return true
    } catch {
      accessToken = null
      return false
    } finally {
      refreshing = null
    }
  })()
  return refreshing
}

export type Query = Record<string, string | number | boolean | null | undefined>

export function withQuery(path: string, query?: Query): string {
  if (!query) return path
  const params = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '') params.set(k, String(v))
  }
  const qs = params.toString()
  return qs ? `${path}?${qs}` : path
}

interface RequestOptions {
  method?: string
  body?: unknown
  query?: Query
  signal?: AbortSignal
}

export async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const url = withQuery(path, opts.query)
  const send = () => {
    const headers: Record<string, string> = { Accept: 'application/json' }
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json'
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`
    return fetch(url, {
      method: opts.method ?? 'GET',
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      credentials: 'same-origin',
      signal: opts.signal,
    })
  }
  let resp = await send()
  if (resp.status === 401 && !path.startsWith('/admin/v1/auth/')) {
    if (await refreshSession()) {
      resp = await send()
    } else {
      sessionListeners.forEach((fn) => fn())
    }
  }
  if (!resp.ok) throw await parseError(resp)
  if (resp.status === 204) return undefined as T
  const text = await resp.text()
  return (text ? JSON.parse(text) : undefined) as T
}

export const api = {
  get: <T>(path: string, query?: Query, signal?: AbortSignal) =>
    request<T>(path, { query, signal }),
  post: <T>(path: string, body?: unknown) => request<T>(path, { method: 'POST', body }),
  put: <T>(path: string, body?: unknown) => request<T>(path, { method: 'PUT', body }),
  patch: <T>(path: string, body?: unknown) => request<T>(path, { method: 'PATCH', body }),
  del: <T = void>(path: string) => request<T>(path, { method: 'DELETE' }),
}

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    const where = err.param ? ` (${err.param})` : ''
    return `${err.message}${where}`
  }
  if (err instanceof Error) return err.message
  return 'Something went wrong.'
}

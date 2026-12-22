import { afterEach, describe, expect, it, vi } from 'vitest'

import { analyticsQuery, filterSearch, resolveWindow } from './useFilters'

describe('resolveWindow', () => {
  afterEach(() => vi.useRealTimers())

  it('computes relative ranges at call time', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-22T12:00:00Z'))
    expect(resolveWindow({ range: '24h', start: null, end: null })).toEqual({
      from: '2026-12-21T12:00:00.000Z',
      to: '2026-12-22T12:00:00.000Z',
    })
  })

  it('treats a custom end day as inclusive (UTC)', () => {
    expect(resolveWindow({ range: 'custom', start: '2026-12-01', end: '2026-12-07' })).toEqual({
      from: '2026-12-01T00:00:00.000Z',
      to: '2026-12-08T00:00:00.000Z',
    })
  })
})

describe('analyticsQuery', () => {
  it('maps filters to API parameters and omits unset dimensions', () => {
    const q = analyticsQuery({ range: '7d', start: null, end: null, project: 'p1', provider: null, model: 'm1' })
    expect(q.project_id).toBe('p1')
    expect(q.provider).toBeUndefined()
    expect(q.model_id).toBe('m1')
    expect(q.from && q.to).toBeTruthy()
  })
})

describe('filterSearch', () => {
  it('carries only filter keys across navigation', () => {
    expect(filterSearch(new URLSearchParams('range=7d&project=p1&run=r9'))).toBe('?range=7d&project=p1')
    expect(filterSearch(new URLSearchParams('run=r9'))).toBe('')
  })
})

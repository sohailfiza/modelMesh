import { useCallback, useMemo } from 'react'
import { useSearchParams } from 'react-router'

// Dashboard filters live in the URL so every chart, stat and table on a page reads the same
// slice, links are shareable, and the sidebar carries them from page to page.

export const RANGES = [
  { id: '24h', label: 'Last 24 hours', hours: 24 },
  { id: '7d', label: 'Last 7 days', hours: 24 * 7 },
  { id: '30d', label: 'Last 30 days', hours: 24 * 30 },
  { id: '90d', label: 'Last 90 days', hours: 24 * 90 },
] as const

export type RangeId = (typeof RANGES)[number]['id'] | 'custom'

export interface Filters {
  range: RangeId
  /** yyyy-mm-dd, custom range only (inclusive start, inclusive end day) */
  start: string | null
  end: string | null
  project: string | null
  provider: string | null
  model: string | null
}

export const FILTER_KEYS = ['range', 'start', 'end', 'project', 'provider', 'model'] as const

export function useFilters() {
  const [params, setParams] = useSearchParams()
  const filters: Filters = useMemo(() => {
    const raw = params.get('range')
    const range: RangeId =
      raw === 'custom' || RANGES.some((r) => r.id === raw) ? (raw as RangeId) : '30d'
    return {
      range,
      start: params.get('start'),
      end: params.get('end'),
      project: params.get('project'),
      provider: params.get('provider'),
      model: params.get('model'),
    }
  }, [params])

  const update = useCallback(
    (patch: Partial<Filters>) => {
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          for (const [k, v] of Object.entries(patch)) {
            if (v === null || v === undefined || v === '') next.delete(k)
            else next.set(k, String(v))
          }
          return next
        },
        { replace: true },
      )
    },
    [setParams],
  )

  return { filters, update }
}

/**
 * The concrete window for a filter set. Computed at fetch time (not render time) so that a
 * relative range does not change the query key every render.
 */
export function resolveWindow(f: Pick<Filters, 'range' | 'start' | 'end'>): {
  from: string
  to: string
} {
  if (f.range === 'custom' && f.start && f.end) {
    const from = new Date(`${f.start}T00:00:00Z`)
    const to = new Date(`${f.end}T00:00:00Z`)
    to.setUTCDate(to.getUTCDate() + 1)
    return { from: from.toISOString(), to: to.toISOString() }
  }
  const hours = RANGES.find((r) => r.id === f.range)?.hours ?? 24 * 30
  const to = new Date()
  const from = new Date(to.getTime() - hours * 3600_000)
  return { from: from.toISOString(), to: to.toISOString() }
}

/** Query parameters for the analytics endpoints. */
export function analyticsQuery(f: Filters): Record<string, string | undefined> {
  const w = resolveWindow(f)
  return {
    from: w.from,
    to: w.to,
    project_id: f.project ?? undefined,
    provider: f.provider ?? undefined,
    model_id: f.model ?? undefined,
  }
}

/** The search string to carry filters across navigation (only filter keys). */
export function filterSearch(params: URLSearchParams): string {
  const keep = new URLSearchParams()
  for (const k of FILTER_KEYS) {
    const v = params.get(k)
    if (v) keep.set(k, v)
  }
  const s = keep.toString()
  return s ? `?${s}` : ''
}

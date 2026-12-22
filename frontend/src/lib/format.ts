// Number, money, duration and date formatting. Missing values render as an em dash, never 0:
// "no data" and "zero" are different facts.

export const DASH = '—'

const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 })
const whole = new Intl.NumberFormat('en-US')

export function num(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  return whole.format(v)
}

/** 1,284 / 12.9K / 4.2M: full figures under 10,000, compact above. */
export function count(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  return Math.abs(v) < 10_000 ? whole.format(v) : compact.format(v)
}

/** Money arrives as a decimal string; show sub-cent amounts with enough precision to be useful. */
export function usd(v: string | number | null | undefined, opts: { precise?: boolean } = {}): string {
  if (v === null || v === undefined || v === '') return DASH
  const n = typeof v === 'string' ? Number(v) : v
  if (Number.isNaN(n)) return DASH
  if (n === 0) return '$0.00'
  const abs = Math.abs(n)
  if (opts.precise || abs < 0.01) {
    const digits = abs < 0.0001 ? 8 : abs < 0.01 ? 6 : 4
    return `$${n.toFixed(digits).replace(/0+$/, '').replace(/\.$/, '.00')}`
  }
  if (abs >= 10_000) return `$${compact.format(n)}`
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(n)
}

export function ms(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  if (v >= 10_000) return `${(v / 1000).toFixed(1)} s`
  if (v < 10) return `${v.toFixed(1)} ms`
  return `${whole.format(Math.round(v))} ms`
}

export function pct(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  return `${(v * 100).toFixed(digits)}%`
}

export function signed(v: number | null | undefined, digits = 3): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  const s = v.toFixed(digits)
  return v > 0 ? `+${s}` : s
}

export function interval(ci: [number, number] | null | undefined, f: (n: number) => string): string {
  if (!ci) return DASH
  return `[${f(ci[0])}, ${f(ci[1])}]`
}

const dateTime = new Intl.DateTimeFormat('en-US', {
  year: 'numeric',
  month: 'short',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
})
const dateOnly = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  timeZone: 'UTC',
})

export function dt(v: string | null | undefined): string {
  if (!v) return DASH
  return dateTime.format(new Date(v))
}

/** A UTC day bucket ("2026-12-21") as "Dec 21". */
export function day(v: string | null | undefined): string {
  if (!v) return DASH
  return dateOnly.format(new Date(`${v.slice(0, 10)}T00:00:00Z`))
}

export function ago(v: string | null | undefined): string {
  if (!v) return DASH
  const s = (Date.now() - new Date(v).getTime()) / 1000
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86_400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86_400)} d ago`
}

export function shortId(id: string | null | undefined): string {
  if (!id) return DASH
  return id.slice(-8)
}

/** p-values: four decimals, with a floor so a tiny p never reads as exactly zero. */
export function pValue(p: number | null | undefined): string {
  if (p === null || p === undefined || Number.isNaN(p)) return DASH
  return p < 0.0001 ? '<0.0001' : p.toFixed(4)
}

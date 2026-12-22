import { describe, expect, it } from 'vitest'

import { DASH, count, day, interval, ms, num, pValue, pct, signed, usd } from './format'

describe('format', () => {
  it('renders missing values as a dash, never zero', () => {
    for (const f of [num, count, ms, pct]) expect(f(null)).toBe(DASH)
    expect(usd(null)).toBe(DASH)
    expect(usd('')).toBe(DASH)
    expect(interval(null, String)).toBe(DASH)
  })

  it('keeps full figures under 10,000 and compacts above', () => {
    expect(count(9999)).toBe('9,999')
    expect(count(12_900)).toBe('12.9K')
    expect(count(4_200_000)).toBe('4.2M')
  })

  it('formats money from decimal strings with sub-cent precision', () => {
    expect(usd('0')).toBe('$0.00')
    expect(usd('12.5')).toBe('$12.50')
    expect(usd('0.000123')).toBe('$0.000123')
    expect(usd('0.0000004')).toBe('$0.0000004')
    expect(usd(25_000)).toBe('$25K')
  })

  it('formats durations, percentages and signed values', () => {
    expect(ms(842.4)).toBe('842 ms')
    expect(ms(0.4)).toBe('0.4 ms')
    expect(pValue(0.00001)).toBe('<0.0001')
    expect(pValue(0.0312)).toBe('0.0312')
    expect(ms(12_345)).toBe('12.3 s')
    expect(pct(0.1234)).toBe('12.3%')
    expect(signed(0.5, 1)).toBe('+0.5')
    expect(signed(-0.5, 1)).toBe('-0.5')
    expect(interval([0.1, 0.2], (v) => v.toFixed(1))).toBe('[0.1, 0.2]')
  })

  it('labels UTC day buckets without shifting the date', () => {
    expect(day('2026-12-21')).toBe('Dec 21')
  })
})

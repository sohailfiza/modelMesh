import { describe, expect, it } from 'vitest'

import { availabilityTone, parseJsonl, placeholders } from './domain'

describe('parseJsonl', () => {
  it('parses one case per line and skips blank lines', () => {
    const { cases, error } = parseJsonl('{"input": {"prompt": "a"}}\n\n{"input": {"prompt": "b"}}\n')
    expect(error).toBeNull()
    expect(cases).toHaveLength(2)
  })

  it('reports the first invalid line', () => {
    expect(parseJsonl('{"a": 1}\nnot json').error).toBe('Line 2 is not valid JSON.')
    expect(parseJsonl('  \n').error).toBe('Add at least one case.')
  })
})

describe('placeholders', () => {
  it('lists template variables once, in order', () => {
    expect(
      placeholders([
        { role: 'system', content: 'You help with {{ product }}.' },
        { role: 'user', content: '{{question}} about {{ product }}' },
      ]),
    ).toEqual(['product', 'question'])
  })
})

describe('availabilityTone', () => {
  it('maps success ratios to status tones and null to neutral', () => {
    expect(availabilityTone(null)).toBe('neutral')
    expect(availabilityTone(1)).toBe('good')
    expect(availabilityTone(0.97)).toBe('warning')
    expect(availabilityTone(0.9)).toBe('serious')
    expect(availabilityTone(0.5)).toBe('critical')
  })
})

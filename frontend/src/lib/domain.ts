import type { Tone } from '../components/ui'
import type { TemplateMessage } from '../types/api'

/** Status tone for a success ratio (availability, success rate). */
export function availabilityTone(rate: number | null): Tone {
  if (rate === null) return 'neutral'
  if (rate >= 0.99) return 'good'
  if (rate >= 0.95) return 'warning'
  if (rate >= 0.8) return 'serious'
  return 'critical'
}

/** The ``{{ name }}`` placeholders a template uses, in order of first appearance. */
export function placeholders(template: TemplateMessage[]): string[] {
  const seen = new Set<string>()
  for (const m of template)
    for (const match of m.content.matchAll(/\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}/g)) seen.add(match[1]!)
  return [...seen]
}

/** Parse JSON Lines into case objects; reports the first bad line. */
export function parseJsonl(text: string): { cases: unknown[]; error: string | null } {
  const cases: unknown[] = []
  const lines = text.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!.trim()
    if (!line) continue
    try {
      cases.push(JSON.parse(line))
    } catch {
      return { cases: [], error: `Line ${i + 1} is not valid JSON.` }
    }
  }
  if (cases.length === 0) return { cases, error: 'Add at least one case.' }
  return { cases, error: null }
}

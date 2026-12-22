import { useEffect, useState } from 'react'

// Recharts needs concrete colors; read the role tokens from CSS and re-read when the theme
// changes (OS preference or the data-theme toggle), so charts are re-stepped for dark mode
// rather than flipped.

export interface ChartTheme {
  surface: string
  ink: string
  ink2: string
  grid: string
  axis: string
  series: [string, string, string]
}

const read = (): ChartTheme => {
  const s = getComputedStyle(document.documentElement)
  const v = (name: string, fallback: string) => s.getPropertyValue(name).trim() || fallback
  return {
    surface: v('--surface', '#ffffff'),
    ink: v('--ink', '#191919'),
    ink2: v('--ink-2', '#666666'),
    grid: v('--line', '#e7e7e7'),
    axis: v('--axis', '#c2c2c2'),
    series: [v('--series-1', '#257de0'), v('--series-2', '#f47230'), v('--series-3', '#00b894')],
  }
}

export function useChartTheme(): ChartTheme {
  const [theme, setTheme] = useState<ChartTheme>(read)
  useEffect(() => {
    const update = () => setTheme(read())
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)')
    mq?.addEventListener?.('change', update)
    const mo = new MutationObserver(update)
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    return () => {
      mq?.removeEventListener?.('change', update)
      mo.disconnect()
    }
  }, [])
  return theme
}

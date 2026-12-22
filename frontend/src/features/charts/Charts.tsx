import { useState } from 'react'
import type { ReactNode } from 'react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  LabelList,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'

import { DataTable } from '../../components/DataTable'
import type { Column } from '../../components/DataTable'
import { Button, Card, EmptyState } from '../../components/ui'
import { count, day } from '../../lib/format'
import { useChartTheme } from './theme'

// Chart conventions (dataviz skill): bars <= 24px with 4px rounded data-ends, square at the
// baseline; 2px lines; solid hairline grid; one y-axis; a legend only for >= 2 series; every
// chart has a table view so no value is gated behind hover or color.

export interface SeriesDef {
  key: string
  label: string
}

interface TooltipRow {
  name?: string | number
  value?: number | string
  color?: string
  dataKey?: string | number
}

function ChartTooltip({
  active,
  payload,
  label,
  formatValue,
  formatLabel,
}: {
  active?: boolean
  payload?: TooltipRow[]
  label?: string | number
  formatValue: (v: number) => string
  formatLabel?: (l: string) => string
}) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-md border border-line bg-surface px-3 py-2 text-xs shadow-md">
      <div className="mb-1 text-ink-2">{formatLabel ? formatLabel(String(label)) : label}</div>
      {payload.map((p) => (
        <div key={String(p.dataKey)} className="flex items-center gap-2">
          <span className="inline-block h-0.5 w-3 rounded" style={{ background: p.color }} />
          <span className="tabular font-semibold text-ink">{formatValue(Number(p.value))}</span>
          {payload.length > 1 && <span className="text-ink-2">{p.name}</span>}
        </div>
      ))}
    </div>
  )
}

function Legend({ items }: { items: { label: string; color: string; line?: boolean }[] }) {
  return (
    <ul className="mb-2 flex flex-wrap gap-4 text-xs text-ink-2" aria-label="Legend">
      {items.map((i) => (
        <li key={i.label} className="flex items-center gap-1.5">
          <span
            className={i.line ? 'inline-block h-0.5 w-3 rounded' : 'inline-block size-2.5 rounded-sm'}
            style={{ background: i.color }}
          />
          {i.label}
        </li>
      ))}
    </ul>
  )
}

/** A card holding a chart with a Chart/Table switch. ``table`` is the same data, unhidden. */
export function ChartCard<T>({
  title,
  subtitle,
  chart,
  table,
  empty,
  refetching,
}: {
  title: string
  subtitle?: ReactNode
  chart: ReactNode
  table: { columns: Column<T>[]; rows: T[]; rowKey: (r: T) => string }
  empty?: boolean
  refetching?: boolean
}) {
  const [view, setView] = useState<'chart' | 'table'>('chart')
  return (
    <Card
      title={title}
      subtitle={subtitle}
      actions={
        !empty && (
          <Button
            size="sm"
            variant="ghost"
            aria-pressed={view === 'table'}
            onClick={() => setView(view === 'chart' ? 'table' : 'chart')}
          >
            {view === 'chart' ? 'Show table' : 'Show chart'}
          </Button>
        )
      }
    >
      <div className={refetching ? 'is-refetching' : undefined}>
        {empty ? (
          <EmptyState title="No data in this range" />
        ) : view === 'chart' ? (
          chart
        ) : (
          <DataTable {...table} caption={title} dense />
        )}
      </div>
    </Card>
  )
}

const axisTick = { fontSize: 12 }

/** Columns over time (one series, or stacked for parts of a whole). */
export function TimeColumns<T extends object>({
  data,
  x,
  series,
  formatValue = count,
  formatTick = count,
  height = 240,
  stacked,
}: {
  data: T[]
  x: keyof T & string
  series: SeriesDef[]
  formatValue?: (v: number) => string
  formatTick?: (v: number) => string
  height?: number
  stacked?: boolean
}) {
  const t = useChartTheme()
  return (
    <div>
      {series.length > 1 && (
        <Legend items={series.map((s, i) => ({ label: s.label, color: t.series[i] ?? t.series[0] }))} />
      )}
      <ResponsiveContainer width="100%" height={height}>
        <BarChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }} barCategoryGap="20%">
          <CartesianGrid vertical={false} stroke={t.grid} />
          <XAxis
            dataKey={String(x)}
            tickFormatter={(v: string) => day(v)}
            tick={axisTick}
            tickLine={false}
            axisLine={{ stroke: t.axis }}
            minTickGap={16}
          />
          <YAxis
            tickFormatter={formatTick}
            tick={axisTick}
            tickLine={false}
            axisLine={false}
            width={56}
          />
          <Tooltip
            cursor={{ fill: t.grid, opacity: 0.5, stroke: 'none' }}
            content={<ChartTooltip formatValue={formatValue} formatLabel={day} />}
          />
          {series.map((s, i) => (
            <Bar
              key={s.key}
              dataKey={s.key}
              name={s.label}
              stackId={stacked ? 'stack' : undefined}
              fill={t.series[i] ?? t.series[0]}
              maxBarSize={24}
              // the 2px surface gap between stacked segments
              stroke={stacked ? t.surface : undefined}
              strokeWidth={stacked ? 1 : 0}
              radius={!stacked || i === series.length - 1 ? [4, 4, 0, 0] : 0}
              isAnimationActive={false}
            />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

/** A single measure over time as a 2px line with an end marker. */
export function TimeLine<T extends object>({
  data,
  x,
  y,
  label,
  formatValue,
  formatTick,
  height = 240,
}: {
  data: T[]
  x: keyof T & string
  y: keyof T & string
  label: string
  formatValue: (v: number) => string
  formatTick: (v: number) => string
  height?: number
}) {
  const t = useChartTheme()
  const last = data.length - 1
  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart data={data} margin={{ top: 12, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid vertical={false} stroke={t.grid} />
        <XAxis
          dataKey={String(x)}
          tickFormatter={(v: string) => day(v)}
          tick={axisTick}
          tickLine={false}
          axisLine={{ stroke: t.axis }}
          minTickGap={16}
        />
        <YAxis tickFormatter={formatTick} tick={axisTick} tickLine={false} axisLine={false} width={64} />
        <Tooltip
          cursor={{ stroke: t.axis, strokeWidth: 1 }}
          content={<ChartTooltip formatValue={formatValue} formatLabel={day} />}
        />
        <Line
          type="linear"
          dataKey={y}
          name={label}
          stroke={t.series[0]}
          strokeWidth={2}
          strokeLinejoin="round"
          strokeLinecap="round"
          isAnimationActive={false}
          dot={(props: { cx?: number; cy?: number; index?: number }) =>
            props.index === last && props.cx !== undefined && props.cy !== undefined ? (
              <circle
                key="end"
                cx={props.cx}
                cy={props.cy}
                r={4}
                fill={t.series[0]}
                stroke={t.surface}
                strokeWidth={2}
              />
            ) : (
              <g key={props.index} />
            )
          }
          activeDot={{ r: 4, stroke: t.surface, strokeWidth: 2 }}
        />
      </LineChart>
    </ResponsiveContainer>
  )
}

/** Ranked horizontal bars (one series) with the value at each bar's tip. */
export function RankedBars<T extends object>({
  data,
  label,
  value,
  formatValue,
  maxRows = 10,
}: {
  data: T[]
  label: keyof T & string
  value: keyof T & string
  formatValue: (v: number) => string
  maxRows?: number
}) {
  const t = useChartTheme()
  const rows = data.slice(0, maxRows)
  const height = rows.length * 32 + 8
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={rows} layout="vertical" margin={{ top: 4, right: 72, bottom: 4, left: 0 }}>
        <XAxis type="number" hide />
        <YAxis
          type="category"
          dataKey={String(label)}
          tick={axisTick}
          tickLine={false}
          axisLine={{ stroke: t.axis }}
          width={170}
          interval={0}
        />
        <Tooltip
          cursor={{ fill: t.grid, opacity: 0.5, stroke: 'none' }}
          content={<ChartTooltip formatValue={formatValue} />}
        />
        <Bar
          dataKey={String(value)}
          fill={t.series[0]}
          maxBarSize={20}
          radius={[0, 4, 4, 0]}
          isAnimationActive={false}
        >
          <LabelList
            dataKey={value}
            position="right"
            formatter={(v: unknown) => formatValue(Number(v))}
            style={{ fill: t.ink, fontSize: 12, fontVariantNumeric: 'tabular-nums' }}
          />
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  )
}

/** A thin meter: fill carries severity, the track is a lighter step. */
export function Meter({ ratio, label }: { ratio: number; label: string }) {
  const clamped = Math.max(0, Math.min(1, ratio))
  const color = ratio >= 1 ? 'var(--critical)' : ratio >= 0.8 ? 'var(--warning)' : 'var(--accent)'
  return (
    <div
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(ratio * 100)}
      className="h-2 w-full overflow-hidden rounded-full bg-surface-2"
    >
      <div className="h-full rounded-full" style={{ width: `${clamped * 100}%`, background: color }} />
    </div>
  )
}

import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { DataTable } from '../components/DataTable'
import { FilterBar } from '../components/FilterBar'
import { StatTile } from '../components/StatTile'
import { Card, ErrorState, PageHeader, Spinner, StatusPill } from '../components/ui'
import { ChartCard, RankedBars, TimeColumns, TimeLine } from '../features/charts/Charts'
import { orgPath } from '../hooks/queries'
import { analyticsQuery, useFilters } from '../hooks/useFilters'
import { useOrgId } from '../hooks/useOrg'
import { availabilityTone } from '../lib/domain'
import { count, day, ms, num, pct, usd } from '../lib/format'
import { api } from '../services/api'
import type { Overview, UsageSeries } from '../types/api'

export function OverviewPage() {
  const orgId = useOrgId()
  const { filters } = useFilters()
  const overview = useQuery({
    queryKey: ['overview', orgId, filters],
    queryFn: () => api.get<Overview>(orgPath(orgId, '/analytics/overview'), analyticsQuery(filters)),
    placeholderData: keepPreviousData,
  })
  const daily = useQuery({
    queryKey: ['usage', orgId, filters, 'day'],
    queryFn: () =>
      api.get<UsageSeries>(orgPath(orgId, '/analytics/usage'), {
        ...analyticsQuery(filters),
        group_by: 'day',
      }),
    placeholderData: keepPreviousData,
  })

  const o = overview.data
  const rows = (daily.data?.data ?? []).map((r) => ({ ...r, cost: Number(r.cost_usd) }))

  return (
    <>
      <PageHeader
        title="Overview"
        description="Gateway traffic for the selected organization. Every figure is computed from persisted request records for the window shown."
      />
      <FilterBar />
      {overview.isError ? (
        <ErrorState error={overview.error} retry={() => void overview.refetch()} />
      ) : !o ? (
        <Spinner />
      ) : (
        <div className={overview.isPlaceholderData ? 'is-refetching' : undefined}>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <StatTile label="Total requests" value={count(o.requests)} note={`${num(o.fallbacks)} used a fallback`} />
            <StatTile
              label="Successful"
              value={count(o.success)}
              note={o.requests ? `${pct(o.success / o.requests)} of requests` : undefined}
            />
            <StatTile
              label="Failed"
              value={count(o.errors)}
              note={o.cancelled ? `${num(o.cancelled)} cancelled` : undefined}
            />
            <StatTile label="Estimated spend" value={usd(o.cost_usd)} note={o.estimated_usage_requests ? `${num(o.estimated_usage_requests)} requests with estimated usage` : 'All usage provider-reported'} />
            <StatTile label="Average latency" value={ms(o.avg_latency_ms)} note="Successful requests" />
            <StatTile label="P95 latency" value={ms(o.p95_latency_ms)} note="Successful requests" />
            <StatTile
              label="Tokens"
              value={count(o.input_tokens + o.output_tokens)}
              note={`${count(o.input_tokens)} in · ${count(o.output_tokens)} out`}
            />
            <StatTile
              label="Cache hit rate"
              value={pct(o.cache_hit_rate)}
              note={o.cache_hit_rate === null ? 'No cache lookups in range' : 'Exact + semantic hits / lookups'}
            />
          </div>

          <div className="mt-4 grid gap-4 lg:grid-cols-2">
            <ChartCard
              title="Requests per day"
              subtitle="UTC days"
              empty={rows.length === 0}
              refetching={daily.isPlaceholderData}
              chart={<TimeColumns data={rows} x="bucket" series={[{ key: 'requests', label: 'Requests' }]} />}
              table={{
                rows,
                rowKey: (r) => r.bucket ?? 'none',
                columns: [
                  { key: 'd', header: 'Day', cell: (r) => day(r.bucket) },
                  { key: 'r', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                  { key: 's', header: 'Successful', numeric: true, cell: (r) => num(r.success) },
                  { key: 'e', header: 'Failed', numeric: true, cell: (r) => num(r.errors) },
                ],
              }}
            />
            <ChartCard
              title="Spend per day"
              subtitle="Estimated USD, UTC days"
              empty={rows.length === 0}
              refetching={daily.isPlaceholderData}
              chart={
                <TimeLine
                  data={rows}
                  x="bucket"
                  y="cost"
                  label="Spend"
                  formatValue={(v) => usd(v)}
                  formatTick={(v) => usd(v)}
                />
              }
              table={{
                rows,
                rowKey: (r) => r.bucket ?? 'none',
                columns: [
                  { key: 'd', header: 'Day', cell: (r) => day(r.bucket) },
                  { key: 'c', header: 'Spend', numeric: true, cell: (r) => usd(r.cost_usd) },
                  { key: 'cs', header: 'Per successful request', numeric: true, cell: (r) => usd(r.cost_per_success_usd) },
                ],
              }}
            />
            <ChartCard
              title="Model usage distribution"
              subtitle="Requests by final model (top 20)"
              empty={o.model_distribution.length === 0}
              chart={
                <RankedBars
                  data={o.model_distribution.map((m) => ({ ...m, name: m.model ?? m.model_id }))}
                  label="name"
                  value="requests"
                  formatValue={count}
                />
              }
              table={{
                rows: o.model_distribution,
                rowKey: (r) => r.model_id,
                columns: [
                  { key: 'm', header: 'Model', cell: (r) => r.model ?? r.model_id },
                  { key: 'n', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                  {
                    key: 'p',
                    header: 'Share',
                    numeric: true,
                    cell: (r) => pct(o.requests ? r.requests / o.requests : null),
                  },
                ],
              }}
            />
            <Card title="Provider availability" subtitle="Successful provider attempts / attempts (circuit-skipped attempts excluded)">
              <DataTable
                rows={o.provider_availability}
                rowKey={(r) => r.provider}
                empty="No provider calls in this range."
                columns={[
                  { key: 'p', header: 'Provider', cell: (r) => r.provider },
                  {
                    key: 's',
                    header: 'Availability',
                    cell: (r) => (
                      <StatusPill tone={availabilityTone(r.success_rate)}>{pct(r.success_rate, 2)}</StatusPill>
                    ),
                  },
                  { key: 'a', header: 'Attempts', numeric: true, cell: (r) => num(r.attempts) },
                  { key: 'ok', header: 'Successful', numeric: true, cell: (r) => num(r.successful) },
                ]}
              />
            </Card>
          </div>
        </div>
      )}
    </>
  )
}

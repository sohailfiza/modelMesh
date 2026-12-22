import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { FilterBar } from '../components/FilterBar'
import { Card, ErrorState, PageHeader, Select, Spinner } from '../components/ui'
import { ChartCard, RankedBars, TimeColumns } from '../features/charts/Charts'
import { orgPath } from '../hooks/queries'
import { useBucketLabel } from '../hooks/useBucketLabel'
import { analyticsQuery, useFilters } from '../hooks/useFilters'
import { useOrgId } from '../hooks/useOrg'
import { count, ms, num, pct } from '../lib/format'
import { api } from '../services/api'
import type { GroupBy, LatencyRow, UsageSeries } from '../types/api'

const GROUPS: { id: GroupBy; label: string }[] = [
  { id: 'day', label: 'Day' },
  { id: 'month', label: 'Month' },
  { id: 'model', label: 'Model' },
  { id: 'provider', label: 'Provider' },
  { id: 'project', label: 'Project' },
  { id: 'api_key', label: 'API key' },
]


export function UsagePage() {
  const orgId = useOrgId()
  const { filters } = useFilters()
  const [group, setGroup] = useState<GroupBy>('day')
  const label = useBucketLabel()
  const series = useQuery({
    queryKey: ['usage', orgId, filters, group],
    queryFn: () =>
      api.get<UsageSeries>(orgPath(orgId, '/analytics/usage'), {
        ...analyticsQuery(filters),
        group_by: group,
      }),
    placeholderData: keepPreviousData,
  })
  const latency = useQuery({
    queryKey: ['latency', orgId, filters],
    queryFn: () =>
      api.get<{ data: LatencyRow[] }>(orgPath(orgId, '/analytics/latency'), analyticsQuery(filters)),
    placeholderData: keepPreviousData,
  })

  const timeBased = group === 'day' || group === 'month'
  const rows = (series.data?.data ?? []).map((r) => ({ ...r, name: label(r, group) }))
  const ranked = [...rows].sort((a, b) => b.total_tokens - a.total_tokens)

  return (
    <>
      <PageHeader
        title="Usage analytics"
        description="Requests and tokens from the request log. Token counts are provider-reported unless marked estimated."
        actions={
          <Select aria-label="Group by" value={group} onChange={(e) => setGroup(e.target.value as GroupBy)}>
            {GROUPS.map((g) => (
              <option key={g.id} value={g.id}>
                Group by {g.label.toLowerCase()}
              </option>
            ))}
          </Select>
        }
      />
      <FilterBar />
      {series.isError ? (
        <ErrorState error={series.error} retry={() => void series.refetch()} />
      ) : !series.data ? (
        <Spinner />
      ) : (
        <div className="grid gap-4">
          <ChartCard
            title={timeBased ? 'Tokens over time' : `Tokens by ${group.replace('_', ' ')}`}
            subtitle={timeBased ? 'Input and output tokens, UTC buckets' : 'Total tokens, highest first'}
            empty={rows.length === 0}
            refetching={series.isPlaceholderData}
            chart={
              timeBased ? (
                <TimeColumns
                  data={rows}
                  x="bucket"
                  stacked
                  series={[
                    { key: 'input_tokens', label: 'Input tokens' },
                    { key: 'output_tokens', label: 'Output tokens' },
                  ]}
                />
              ) : (
                <RankedBars data={ranked} label="name" value="total_tokens" formatValue={count} />
              )
            }
            table={{
              rows,
              rowKey: (r) => r.bucket ?? 'none',
              columns: [
                { key: 'b', header: GROUPS.find((g) => g.id === group)?.label, cell: (r) => r.name },
                { key: 'in', header: 'Input tokens', numeric: true, cell: (r) => num(r.input_tokens) },
                { key: 'out', header: 'Output tokens', numeric: true, cell: (r) => num(r.output_tokens) },
                { key: 't', header: 'Total', numeric: true, cell: (r) => num(r.total_tokens) },
              ],
            }}
          />
          <Card title="Requests" subtitle={`Grouped by ${group.replace('_', ' ')}`}>
            <DataTable
              rows={rows}
              rowKey={(r) => r.bucket ?? 'none'}
              columns={[
                { key: 'b', header: GROUPS.find((g) => g.id === group)?.label, cell: (r) => r.name },
                { key: 'r', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                { key: 's', header: 'Successful', numeric: true, cell: (r) => num(r.success) },
                { key: 'e', header: 'Failed', numeric: true, cell: (r) => num(r.errors) },
                {
                  key: 'er',
                  header: 'Error rate',
                  numeric: true,
                  cell: (r) => pct(r.requests ? r.errors / r.requests : null),
                },
                {
                  key: 'est',
                  header: 'Estimated usage',
                  numeric: true,
                  cell: (r) => num(r.estimated_usage_requests),
                },
              ]}
            />
          </Card>
          <Card
            title="Latency by model"
            subtitle="Successful requests. Gateway overhead is time spent in ModelMesh excluding the provider call."
          >
            {latency.isError ? (
              <ErrorState error={latency.error} />
            ) : (
              <DataTable
                rows={latency.data?.data ?? []}
                rowKey={(r) => r.model_id}
                columns={[
                  { key: 'm', header: 'Model', cell: (r) => r.model ?? r.model_id },
                  { key: 'n', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                  { key: 'p50', header: 'P50', numeric: true, cell: (r) => ms(r.latency_ms.p50) },
                  { key: 'p95', header: 'P95', numeric: true, cell: (r) => ms(r.latency_ms.p95) },
                  { key: 'p99', header: 'P99', numeric: true, cell: (r) => ms(r.latency_ms.p99) },
                  { key: 'tt', header: 'TTFT P50 (stream)', numeric: true, cell: (r) => ms(r.ttft_ms.p50) },
                  {
                    key: 'ov',
                    header: 'Overhead P50 / P95',
                    numeric: true,
                    cell: (r) => `${ms(r.gateway_overhead_ms.p50)} / ${ms(r.gateway_overhead_ms.p95)}`,
                  },
                ]}
              />
            )}
          </Card>
        </div>
      )}
    </>
  )
}

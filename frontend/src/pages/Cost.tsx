import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { DataTable } from '../components/DataTable'
import { FilterBar } from '../components/FilterBar'
import { StatTile } from '../components/StatTile'
import { Card, ErrorState, PageHeader, Spinner } from '../components/ui'
import { ChartCard, RankedBars, TimeLine } from '../features/charts/Charts'
import { orgPath } from '../hooks/queries'
import { useBucketLabel } from '../hooks/useBucketLabel'
import { analyticsQuery, useFilters } from '../hooks/useFilters'
import { useOrgId } from '../hooks/useOrg'
import { day, num, pct, usd } from '../lib/format'
import { api } from '../services/api'
import type { GroupBy, UsageSeries } from '../types/api'

function useCost(group: GroupBy) {
  const orgId = useOrgId()
  const { filters } = useFilters()
  return useQuery({
    queryKey: ['cost', orgId, filters, group],
    queryFn: () =>
      api.get<UsageSeries>(orgPath(orgId, '/analytics/cost'), {
        ...analyticsQuery(filters),
        group_by: group,
      }),
    placeholderData: keepPreviousData,
  })
}

export function CostPage() {
  const byDay = useCost('day')
  const byModel = useCost('model')
  const byProject = useCost('project')
  const byProvider = useCost('provider')
  const label = useBucketLabel()

  const days = (byDay.data?.data ?? []).map((r) => ({ ...r, cost: Number(r.cost_usd) }))
  const total = days.reduce((s, r) => s + Number(r.cost_usd), 0)
  const success = days.reduce((s, r) => s + r.success, 0)
  const estimated = days.reduce((s, r) => s + r.estimated_usage_requests, 0)
  const requests = days.reduce((s, r) => s + r.requests, 0)
  const models = (byModel.data?.data ?? [])
    .map((r) => ({ ...r, name: label(r, 'model'), cost: Number(r.cost_usd) }))
    .sort((a, b) => b.cost - a.cost)

  const breakdown = (group: GroupBy, data: UsageSeries | undefined) =>
    (data?.data ?? [])
      .map((r) => ({ ...r, name: label(r, group) }))
      .sort((a, b) => Number(b.cost_usd) - Number(a.cost_usd))

  return (
    <>
      <PageHeader
        title="Cost analytics"
        description="Estimated spend computed at request time from the versioned pricing registry. These are estimates, not provider invoices."
      />
      <FilterBar />
      {byDay.isError ? (
        <ErrorState error={byDay.error} retry={() => void byDay.refetch()} />
      ) : !byDay.data ? (
        <Spinner />
      ) : (
        <div className="grid gap-4">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <StatTile label="Estimated spend" value={usd(total)} />
            <StatTile label="Cost per successful request" value={success ? usd(total / success) : '—'} />
            <StatTile label="Successful requests" value={num(success)} />
            <StatTile
              label="Estimated usage"
              value={pct(requests ? estimated / requests : null)}
              note="Share of requests where the provider reported no token counts"
            />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <ChartCard
              title="Spend per day"
              subtitle="UTC days"
              empty={days.length === 0}
              refetching={byDay.isPlaceholderData}
              chart={
                <TimeLine data={days} x="bucket" y="cost" label="Spend" formatValue={(v) => usd(v)} formatTick={(v) => usd(v)} />
              }
              table={{
                rows: days,
                rowKey: (r) => r.bucket ?? 'none',
                columns: [
                  { key: 'd', header: 'Day', cell: (r) => day(r.bucket) },
                  { key: 'c', header: 'Spend', numeric: true, cell: (r) => usd(r.cost_usd) },
                  { key: 'r', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                ],
              }}
            />
            <ChartCard
              title="Spend by model"
              subtitle="Highest first"
              empty={models.length === 0}
              refetching={byModel.isPlaceholderData}
              chart={<RankedBars data={models} label="name" value="cost" formatValue={(v) => usd(v)} />}
              table={{
                rows: models,
                rowKey: (r) => r.bucket ?? 'none',
                columns: [
                  { key: 'm', header: 'Model', cell: (r) => r.name },
                  { key: 'c', header: 'Spend', numeric: true, cell: (r) => usd(r.cost_usd) },
                  { key: 'cs', header: 'Per success', numeric: true, cell: (r) => usd(r.cost_per_success_usd) },
                ],
              }}
            />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            {(
              [
                ['Spend by project', 'project', byProject.data],
                ['Spend by provider', 'provider', byProvider.data],
              ] as const
            ).map(([title, group, data]) => (
              <Card key={group} title={title}>
                <DataTable
                  rows={breakdown(group, data)}
                  rowKey={(r) => r.bucket ?? 'none'}
                  columns={[
                    { key: 'n', header: group === 'project' ? 'Project' : 'Provider', cell: (r) => r.name },
                    { key: 'c', header: 'Spend', numeric: true, cell: (r) => usd(r.cost_usd) },
                    { key: 'r', header: 'Requests', numeric: true, cell: (r) => num(r.requests) },
                    { key: 'cs', header: 'Per success', numeric: true, cell: (r) => usd(r.cost_per_success_usd) },
                    { key: 'sh', header: 'Share', numeric: true, cell: (r) => pct(total ? Number(r.cost_usd) / total : null) },
                  ]}
                />
              </Card>
            ))}
          </div>
        </div>
      )}
    </>
  )
}

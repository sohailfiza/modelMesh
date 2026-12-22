import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useSearchParams } from 'react-router'

import { DataTable } from '../components/DataTable'
import { ProjectPicker } from '../components/FilterBar'
import {
  Card,
  EmptyState,
  ErrorState,
  KeyValue,
  Notice,
  PageHeader,
  Select,
  Spinner,
  StatusPill,
} from '../components/ui'
import type { Tone } from '../components/ui'
import { ChartCard, RankedBars } from '../features/charts/Charts'
import { projectPath } from '../hooks/queries'
import { useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { DASH, interval, ms, num, pct, pValue, signed, usd } from '../lib/format'
import { api } from '../services/api'
import type { EvalReport, EvalRun, EvalVerdict, Page, ReportComparison } from '../types/api'

const VERDICT: Record<EvalVerdict, { tone: Tone; text: (c: ReportComparison) => string }> = {
  a_better: { tone: 'good', text: (c) => `${c.a} better` },
  b_better: { tone: 'good', text: (c) => `${c.b} better` },
  no_significant_difference: { tone: 'neutral', text: () => 'No significant difference' },
  insufficient_data: { tone: 'warning', text: () => 'Insufficient data' },
}

export function ComparisonsPage() {
  const orgId = useOrgId()
  const { projectId } = useCurrentProject()
  const [params, setParams] = useSearchParams()
  const runs = useQuery({
    queryKey: ['eval-runs-done', orgId, projectId],
    queryFn: () => api.get<Page<EvalRun>>(projectPath(orgId, projectId!, '/eval-runs'), { limit: 200 }),
    enabled: Boolean(projectId),
    select: (p) => p.data.filter((r) => ['completed', 'cancelled', 'failed'].includes(r.status) || (r.completed_pairs ?? 0) > 0),
  })
  const runId = params.get('run') ?? runs.data?.[0]?.id ?? null
  const report = useQuery({
    queryKey: ['eval-report', orgId, projectId, runId],
    queryFn: () => api.get<EvalReport>(projectPath(orgId, projectId!, `/eval-runs/${runId}/report`)),
    enabled: Boolean(projectId && runId),
  })
  const rep = report.data
  const metricNames = rep ? [...new Set(rep.targets.flatMap((t) => Object.keys(t.metrics)))] : []
  const [metric, setMetric] = useState<string | null>(null)
  const chosen = metric && metricNames.includes(metric) ? metric : (metricNames[0] ?? null)

  return (
    <>
      <PageHeader
        title="Model comparisons"
        description="Side-by-side results of an evaluation run. Differences are only called when the paired test clears alpha with enough paired results; otherwise the verdict says so."
        actions={
          <>
            <ProjectPicker />
            <Select
              aria-label="Run"
              className="w-80"
              value={runId ?? ''}
              onChange={(e) =>
                setParams((p) => {
                  const n = new URLSearchParams(p)
                  n.set('run', e.target.value)
                  return n
                })
              }
            >
              {(runs.data ?? []).length === 0 && <option value="">No runs with results</option>}
              {(runs.data ?? []).map((r) => (
                <option key={r.id} value={r.id}>{r.name} ({r.status})</option>
              ))}
            </Select>
          </>
        }
      />
      {!runId ? (
        <EmptyState title="No evaluation results yet">Run an evaluation with two or more targets to compare models.</EmptyState>
      ) : report.isError ? (
        <ErrorState error={report.error} />
      ) : !rep ? (
        <Spinner />
      ) : (
        <div className="grid gap-4">
          <Card title="Targets" subtitle={`${num(rep.cases)} cases × ${num(rep.repetitions)} repetition(s) · ${num(rep.results)} results · run ${rep.status}`}>
            <DataTable
              rows={rep.targets}
              rowKey={(t) => t.target_id}
              columns={[
                { key: 'l', header: 'Target', cell: (t) => <div><div className="font-medium">{t.label}</div><div className="text-xs text-ink-2">{t.model}</div></div> },
                { key: 'f', header: 'Failure rate', numeric: true, cell: (t) => `${pct(t.failure_rate)} (${num(t.errors)}/${num(t.results)})` },
                { key: 'p50', header: 'Latency P50', numeric: true, cell: (t) => ms(t.latency_ms.p50) },
                { key: 'p95', header: 'Latency P95', numeric: true, cell: (t) => ms(t.latency_ms.p95) },
                { key: 'tok', header: 'Tokens in / out', numeric: true, cell: (t) => `${num(t.tokens.input)} / ${num(t.tokens.output)}` },
                { key: 'c', header: 'Cost', numeric: true, cell: (t) => usd(t.cost_usd) },
                { key: 'cs', header: 'Per success', numeric: true, cell: (t) => usd(t.cost_per_success_usd) },
              ]}
            />
          </Card>

          {chosen && (
            <div className="grid gap-4 lg:grid-cols-2">
              <ChartCard
                title={`Mean ${chosen}`}
                subtitle="Per target; 95% intervals in the table view"
                chart={
                  <>
                    <div className="mb-2">
                      <Select aria-label="Metric" className="w-56" value={chosen} onChange={(e) => setMetric(e.target.value)}>
                        {metricNames.map((m) => <option key={m} value={m}>{m}</option>)}
                      </Select>
                    </div>
                    <RankedBars
                      data={rep.targets.map((t) => ({ label: t.label, mean: t.metrics[chosen]?.mean ?? 0 }))}
                      label="label"
                      value="mean"
                      formatValue={(v) => v.toFixed(3)}
                    />
                  </>
                }
                table={{
                  rows: rep.targets,
                  rowKey: (t) => t.target_id,
                  columns: [
                    { key: 'l', header: 'Target', cell: (t) => t.label },
                    { key: 'n', header: 'n', numeric: true, cell: (t) => num(t.metrics[chosen]?.n) },
                    { key: 'm', header: 'Mean', numeric: true, cell: (t) => t.metrics[chosen]?.mean?.toFixed(3) ?? DASH },
                    { key: 'ci', header: '95% CI', numeric: true, cell: (t) => interval(t.metrics[chosen]?.ci95, (v) => v.toFixed(3)) },
                    { key: 'pr', header: 'Pass rate', numeric: true, cell: (t) => pct(t.metrics[chosen]?.pass_rate ?? null) },
                    { key: 'pci', header: 'Pass 95% CI (Wilson)', numeric: true, cell: (t) => interval(t.metrics[chosen]?.pass_ci95, (v) => pct(v)) },
                  ],
                }}
              />
              <Card title="Metric notes">
                {rep.targets[0]?.metrics[chosen]?.model_graded && (
                  <div className="mb-3"><Notice tone="warning">{chosen} is model-graded: scores are the judge model&apos;s opinion, not ground truth.</Notice></div>
                )}
                <KeyValue
                  items={rep.targets.map((t) => [
                    t.label,
                    `${num(t.metrics[chosen]?.unscored ?? 0)} unscored · ${num(t.metrics[chosen]?.errors_excluded ?? 0)} errored results excluded`,
                  ])}
                />
              </Card>
            </div>
          )}

          <Card title="Pairwise comparisons" subtitle="Paired by case and repetition; pairs where either side errored are excluded.">
            <DataTable
              rows={rep.comparisons}
              rowKey={(c) => `${c.metric}-${c.a}-${c.b}`}
              empty="Comparisons need at least two targets."
              columns={[
                { key: 'm', header: 'Metric', cell: (c) => c.metric },
                { key: 'ab', header: 'A vs B', cell: (c) => `${c.a} vs ${c.b}` },
                { key: 'n', header: 'Paired n', numeric: true, cell: (c) => num(c.n_paired) },
                {
                  key: 'e',
                  header: 'Effect',
                  numeric: true,
                  cell: (c) =>
                    c.kind === 'binary'
                      ? `only A ${num(c.only_a_passed)} · only B ${num(c.only_b_passed)} · p${pValue(c.p_value).startsWith('<') ? '' : '='}${pValue(c.p_value)}`
                      : `${signed(c.mean_diff ?? null)} ${interval(c.ci95, (v) => signed(v))}`,
                },
                { key: 'v', header: 'Verdict', cell: (c) => <StatusPill tone={VERDICT[c.verdict].tone}>{VERDICT[c.verdict].text(c)}</StatusPill> },
                { key: 't', header: 'Test', cell: (c) => <span className="text-xs text-ink-2">{c.test}</span> },
              ]}
            />
          </Card>

          <div className="grid gap-4 lg:grid-cols-2">
            <Card title="Limitations">
              {Object.keys(rep.limitations).length === 0 ? (
                <p className="text-sm text-ink-2">None recorded.</p>
              ) : (
                <div className="flex flex-col gap-2">
                  {Object.entries(rep.limitations).map(([k, v]) => (
                    <Notice key={k} tone="warning"><strong>{k.replaceAll('_', ' ')}</strong>: {Array.isArray(v) ? v.join(', ') : String(v)}</Notice>
                  ))}
                </div>
              )}
            </Card>
            <Card title="Methodology">
              <KeyValue items={Object.entries(rep.methodology).map(([k, v]) => [k.replaceAll('_', ' '), String(v)])} />
            </Card>
          </div>
        </div>
      )}
    </>
  )
}

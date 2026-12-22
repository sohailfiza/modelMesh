import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { ProjectPicker } from '../components/FilterBar'
import { JsonEditor } from '../components/JsonEditor'
import {
  Button,
  Card,
  EmptyState,
  ErrorState,
  FormError,
  KeyValue,
  Modal,
  Notice,
  PageHeader,
  Spinner,
  StatusPill,
  Tag,
} from '../components/ui'
import type { Tone } from '../components/ui'
import { projectPath } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { DASH, dt, interval, ms, num, pct, pValue, signed, usd } from '../lib/format'
import { api } from '../services/api'
import type { Experiment, ExperimentMetric, ExperimentResults, ExperimentVerdict } from '../types/api'

const STATUS_TONE: Record<Experiment['status'], Tone> = { draft: 'neutral', running: 'info', paused: 'warning', completed: 'good' }
const VERDICT: Record<ExperimentVerdict, [Tone, string]> = {
  variant_better: ['good', 'Variant better'],
  control_better: ['good', 'Control better'],
  no_significant_difference: ['neutral', 'No significant difference'],
  insufficient_data: ['warning', 'Insufficient data'],
}
const METRICS: ExperimentMetric[] = ['error_rate', 'latency_ms', 'cost_usd', 'feedback_score']

const NEW_EXPERIMENT = {
  name: 'echo vs lorem',
  hypothesis: 'lorem is no worse on error rate and cheaper',
  assignment_unit: 'end_user',
  match: { model: 'mock/echo' },
  variants: [
    { name: 'control', weight: 5000 },
    { name: 'lorem', weight: 5000, model: 'mock/lorem' },
  ],
  primary_metric: 'error_rate',
  min_samples_per_variant: 200,
  alpha: 0.05,
}

function fmtMetric(m: ExperimentMetric, v: number | null | undefined): string {
  if (v === null || v === undefined) return DASH
  if (m === 'error_rate') return pct(v, 2)
  if (m === 'latency_ms') return ms(v)
  if (m === 'cost_usd') return usd(v, { precise: true })
  return v.toFixed(3)
}

export function ExperimentsPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId, none } = useCurrentProject()
  const [creating, setCreating] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const key = ['experiments', orgId, projectId]
  const list = useQuery({
    queryKey: key,
    queryFn: () => api.get<Experiment[]>(projectPath(orgId, projectId!, '/experiments')),
    enabled: Boolean(projectId),
  })
  const create = useAction(
    (body: unknown) => api.post<Experiment>(projectPath(orgId, projectId!, '/experiments'), body),
    [key],
    (e) => {
      setCreating(false)
      setOpen(e.id)
    },
  )
  return (
    <>
      <PageHeader
        title="Experiments"
        description="A/B tests on live gateway traffic. Requests matching the experiment are assigned to a variant by a deterministic hash of the assignment unit, and every assignment is recorded."
        actions={
          <>
            <ProjectPicker />
            {can('developer') && projectId && <Button variant="primary" onClick={() => setCreating(true)}>New experiment</Button>}
          </>
        }
      />
      {none ? (
        <EmptyState title="No projects yet">Create a project first.</EmptyState>
      ) : (
        <Card bodyClassName="p-2">
          {list.isError ? (
            <ErrorState error={list.error} />
          ) : !list.data ? (
            <Spinner />
          ) : (
            <DataTable
              rows={list.data}
              rowKey={(e) => e.id}
              onRowClick={(e) => setOpen(e.id)}
              empty="No experiments in this project."
              columns={[
                { key: 'n', header: 'Name', cell: (e) => <span className="font-medium">{e.name}</span> },
                { key: 's', header: 'Status', cell: (e) => <StatusPill tone={STATUS_TONE[e.status]}>{e.status}</StatusPill> },
                { key: 'm', header: 'Matches', cell: (e) => [e.match.model, e.match.prompt && `prompt ${e.match.prompt}`].filter(Boolean).join(' · ') },
                { key: 'v', header: 'Variants', cell: (e) => e.variants.map((v) => `${v.name} ${v.weight / 100}%`).join(' / ') },
                { key: 'p', header: 'Primary metric', cell: (e) => <Tag>{e.primary_metric}</Tag> },
                { key: 'st', header: 'Started', cell: (e) => dt(e.started_at) },
              ]}
            />
          )}
        </Card>
      )}
      <Modal open={creating} title="New experiment" onClose={() => setCreating(false)} wide>
        <p className="mb-2 text-xs text-ink-2">
          Weights are basis points and must sum to 10000; the first variant is the control. A variant may set a <code>model</code>
          and/or a <code>prompt_version</code> (when matching a prompt). Pick <code>min_samples_per_variant</code> before starting:
          no verdict is given below it.
        </p>
        <JsonEditor initial={NEW_EXPERIMENT} submitLabel="Create draft" busy={create.isPending} error={create.error} onSubmit={(v) => create.mutate(v)} />
      </Modal>
      {projectId && <ExperimentModal orgId={orgId} projectId={projectId} id={open} onClose={() => setOpen(null)} canEdit={can('developer')} />}
    </>
  )
}

function ExperimentModal({ orgId, projectId, id, onClose, canEdit }: { orgId: string; projectId: string; id: string | null; onClose: () => void; canEdit: boolean }) {
  const key = ['experiment', orgId, projectId, id]
  const exp = useQuery({
    queryKey: key,
    queryFn: () => api.get<Experiment>(projectPath(orgId, projectId, `/experiments/${id}`)),
    enabled: Boolean(id),
  })
  const results = useQuery({
    queryKey: ['experiment-results', orgId, projectId, id],
    queryFn: () => api.get<ExperimentResults>(projectPath(orgId, projectId, `/experiments/${id}/results`)),
    enabled: Boolean(id) && exp.data?.status !== 'draft',
  })
  const act = useAction(
    (action: 'start' | 'pause' | 'complete') => api.post<Experiment>(projectPath(orgId, projectId, `/experiments/${id}/${action}`)),
    [key, ['experiments', orgId, projectId], ['experiment-results', orgId, projectId, id]],
  )
  const e = exp.data
  const res = results.data?.result
  return (
    <Modal open={Boolean(id)} title={e?.name ?? 'Experiment'} onClose={onClose} wide>
      {exp.isError ? (
        <ErrorState error={exp.error} />
      ) : !e ? (
        <Spinner />
      ) : (
        <div className="flex flex-col gap-5">
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill tone={STATUS_TONE[e.status]}>{e.status}</StatusPill>
            {canEdit && (e.status === 'draft' || e.status === 'paused') && <Button size="sm" variant="primary" onClick={() => act.mutate('start')}>{e.status === 'draft' ? 'Start' : 'Resume'}</Button>}
            {canEdit && e.status === 'running' && <Button size="sm" onClick={() => act.mutate('pause')}>Pause</Button>}
            {canEdit && (e.status === 'running' || e.status === 'paused') && (
              <Button size="sm" variant="danger" onClick={() => { if (confirm('Complete the experiment? Assignment stops and results are frozen.')) act.mutate('complete') }}>Complete</Button>
            )}
            <FormError error={act.error} />
          </div>
          <KeyValue
            items={[
              ['Hypothesis', e.hypothesis ?? DASH],
              ['Assignment unit', e.assignment_unit],
              ['Matches', [e.match.model && `model ${e.match.model}`, e.match.prompt && `prompt ${e.match.prompt}`].filter(Boolean).join(', ')],
              ['Primary metric', e.primary_metric],
              ['Minimum samples per variant', num(e.min_samples_per_variant)],
              ['Alpha', String(e.alpha)],
              ['Window', `${dt(e.starts_at)} → ${dt(e.ends_at)}`],
              ['Started / completed', `${dt(e.started_at)} / ${dt(e.completed_at)}`],
            ]}
          />
          {e.status === 'draft' ? (
            <Notice>Results appear once the experiment starts receiving traffic.</Notice>
          ) : results.isError ? (
            <ErrorState error={results.error} />
          ) : !res ? (
            <Spinner />
          ) : (
            <>
              <Notice tone={res.status === 'winner' ? 'good' : res.status === 'insufficient_data' ? 'warning' : 'neutral'}>
                {res.status === 'winner' ? (
                  <>Winner on {res.primary_metric}: <strong>{res.winner}</strong>{!results.data?.final && ' (interim — the experiment is not complete)'}</>
                ) : res.status === 'insufficient_data' ? (
                  <>Not enough samples on the primary metric yet (minimum {num(res.min_samples_per_variant)} per variant). No winner is declared.</>
                ) : res.status === 'no_significant_difference' ? (
                  <>No significant difference on {res.primary_metric} at alpha {res.alpha_per_comparison.toPrecision(3)}.</>
                ) : (
                  <>Inconclusive: variants disagree on the primary metric.</>
                )}
              </Notice>
              <div>
                <h3 className="mb-2 text-sm font-semibold">Variants</h3>
                <DataTable
                  dense
                  rows={res.variants}
                  rowKey={(v) => v.name}
                  columns={[
                    { key: 'n', header: 'Variant', cell: (v) => <span className="font-medium">{v.name}{v.ordinal === 0 ? ' (control)' : ''}</span> },
                    { key: 'm', header: 'Model', cell: (v) => v.model ?? 'as requested' },
                    { key: 'w', header: 'Weight', numeric: true, cell: (v) => `${v.weight / 100}%` },
                    { key: 'a', header: 'Requests', numeric: true, cell: (v) => num(v.n) },
                    { key: 'e', header: 'Error rate (95% CI)', numeric: true, cell: (v) => `${pct(v.error_rate, 2)} ${interval(v.error_rate_ci95, (x) => pct(x, 1))}` },
                    { key: 'l', header: 'Latency mean / P95', numeric: true, cell: (v) => `${ms(v.latency_ms.mean)} / ${ms(v.latency_ms.p95)}` },
                    { key: 'c', header: 'Cost mean', numeric: true, cell: (v) => usd(v.cost_usd.mean, { precise: true }) },
                    { key: 'f', header: 'Feedback (n)', numeric: true, cell: (v) => `${v.feedback_score.mean?.toFixed(3) ?? DASH} (${num(v.feedback_score.n)})` },
                  ]}
                />
              </div>
              {res.comparisons.map((c) => (
                <div key={c.variant}>
                  <h3 className="mb-2 text-sm font-semibold">{c.variant} vs {c.control}</h3>
                  <DataTable
                    dense
                    rows={METRICS.map((m) => ({ m, ...c.metrics[m] }))}
                    rowKey={(r) => r.m}
                    columns={[
                      { key: 'm', header: 'Metric', cell: (r) => <span>{r.m}{r.m === res.primary_metric ? ' (primary)' : ''}</span> },
                      { key: 'n', header: 'n (control / variant)', numeric: true, cell: (r) => `${num(r.n[0])} / ${num(r.n[1])}` },
                      { key: 'd', header: 'Difference (variant − control)', numeric: true, cell: (r) => (r.m === 'error_rate' ? (r.diff === null ? DASH : signed(r.diff * 100, 2) + ' pp') : fmtMetric(r.m, r.diff)) },
                      { key: 'ci', header: 'CI', numeric: true, cell: (r) => (r.m === 'error_rate' ? interval(r.ci, (x) => signed(x * 100, 2)) : interval(r.ci, (x) => signed(x, 4))) },
                      { key: 'p', header: 'p', numeric: true, cell: (r) => pValue(r.p_value) },
                      { key: 'v', header: 'Verdict', cell: (r) => <StatusPill tone={VERDICT[r.verdict][0]}>{VERDICT[r.verdict][1]}</StatusPill> },
                    ]}
                  />
                </div>
              ))}
              {res.limitations.length > 0 && (
                <div className="flex flex-col gap-2">
                  {res.limitations.map((l) => (
                    <Notice key={l.code} tone="warning"><strong>{l.code.replaceAll('_', ' ')}</strong>: {l.detail}</Notice>
                  ))}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </Modal>
  )
}

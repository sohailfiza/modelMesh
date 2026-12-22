import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router'

import { DataTable, LoadMore } from '../components/DataTable'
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
import { Meter } from '../features/charts/Charts'
import { orgPath, projectPath, useModels } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { DASH, dt, ms, num, shortId, usd } from '../lib/format'
import { api } from '../services/api'
import type { Dataset, EvalMetricInfo, EvalResult, EvalRun, Page } from '../types/api'

const RUN_TONE: Record<string, Tone> = {
  queued: 'neutral',
  running: 'info',
  completed: 'good',
  failed: 'critical',
  cancelled: 'neutral',
}

export function RunStatus({ run }: { run: EvalRun }) {
  return (
    <StatusPill tone={RUN_TONE[run.status] ?? 'neutral'}>
      {run.status}
      {run.cancel_requested && run.status === 'running' ? ' · cancelling' : ''}
    </StatusPill>
  )
}

function progress(run: EvalRun): number {
  return run.total_pairs ? (run.completed_pairs ?? 0) / run.total_pairs : 0
}

export function EvalRunsPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId, none } = useCurrentProject()
  const navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  const runs = useInfiniteQuery({
    queryKey: ['eval-runs', orgId, projectId],
    queryFn: ({ pageParam }) => api.get<Page<EvalRun>>(projectPath(orgId, projectId!, '/eval-runs'), { limit: 50, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (p) => p.next_cursor ?? undefined,
    enabled: Boolean(projectId),
    refetchInterval: (q) =>
      q.state.data?.pages.some((p) => p.data.some((r) => r.status === 'queued' || r.status === 'running')) ? 3000 : false,
  })
  const rows = runs.data?.pages.flatMap((p) => p.data) ?? []

  return (
    <>
      <PageHeader
        title="Evaluation runs"
        description="A run executes every case of one dataset version against each target (model or prompt version) through the gateway, scores the outputs and stores the results. Runs execute on the background worker."
        actions={
          <>
            <ProjectPicker />
            {can('developer') && projectId && <Button variant="primary" onClick={() => setCreating(true)}>New run</Button>}
          </>
        }
      />
      {none ? (
        <EmptyState title="No projects yet">Create a project first.</EmptyState>
      ) : (
        <Card bodyClassName="p-2">
          {runs.isError ? (
            <ErrorState error={runs.error} />
          ) : !runs.data ? (
            <Spinner />
          ) : (
            <>
              <DataTable
                rows={rows}
                rowKey={(r) => r.id}
                onRowClick={(r) => navigate({ pathname: `/eval-runs/${r.id}`, search: location.search })}
                empty="No runs in this project yet."
                columns={[
                  { key: 'n', header: 'Name', cell: (r) => <span className="font-medium">{r.name}</span> },
                  { key: 's', header: 'Status', cell: (r) => <RunStatus run={r} /> },
                  {
                    key: 'p',
                    header: 'Progress',
                    cell: (r) => (
                      <div className="w-36">
                        <Meter ratio={progress(r)} label={`${r.name} progress`} />
                        <div className="mt-1 text-xs text-ink-2 tabular">{num(r.completed_pairs ?? 0)} / {num(r.total_pairs)}</div>
                      </div>
                    ),
                  },
                  { key: 't', header: 'Targets', cell: (r) => (r.targets ?? []).map((t) => t.label).join(', ') || DASH },
                  { key: 'c', header: 'Cost', numeric: true, cell: (r) => usd(r.cost_usd) },
                  { key: 'cr', header: 'Created', cell: (r) => dt(r.created_at) },
                ]}
              />
              <LoadMore hasMore={runs.hasNextPage} loading={runs.isFetchingNextPage} onClick={() => void runs.fetchNextPage()} />
            </>
          )}
        </Card>
      )}
      {projectId && <NewRunModal open={creating} onClose={() => setCreating(false)} orgId={orgId} projectId={projectId} />}
    </>
  )
}

function NewRunModal({ open, onClose, orgId, projectId }: { open: boolean; onClose: () => void; orgId: string; projectId: string }) {
  const navigate = useNavigate()
  const datasets = useQuery({
    queryKey: ['datasets', orgId, projectId],
    queryFn: () => api.get<Dataset[]>(projectPath(orgId, projectId, '/datasets')),
    enabled: open,
  })
  const metrics = useQuery({
    queryKey: ['eval-metrics', orgId],
    queryFn: () => api.get<EvalMetricInfo[]>(orgPath(orgId, '/metrics')),
    enabled: open,
    staleTime: Infinity,
  })
  const models = useModels()
  const create = useAction(
    (body: unknown) => api.post<EvalRun>(projectPath(orgId, projectId, '/eval-runs'), body),
    [['eval-runs', orgId, projectId]],
    (run) => {
      onClose()
      navigate({ pathname: `/eval-runs/${run.id}`, search: location.search })
    },
  )
  const ds = datasets.data?.find((d) => d.latest_version)
  const refs = (models.data ?? []).filter((m) => m.status === 'active').map((m) => m.ref)
  const ready = datasets.isSuccess && metrics.isSuccess && models.isSuccess
  return (
    <Modal open={open} title="New evaluation run" onClose={onClose} wide>
      {!ready ? (
        <Spinner />
      ) : !ds ? (
        <EmptyState title="No dataset with a version">Create a dataset and upload cases first.</EmptyState>
      ) : (
        <div className="flex flex-col gap-3">
          <Notice tone="warning">
            Targets on real providers make billable calls with this deployment&apos;s credentials. Use <code>max_cost_usd</code> to cap the run; mock/* models cost nothing.
          </Notice>
          <div className="text-xs text-ink-2">
            Datasets: {(datasets.data ?? []).map((d) => <span key={d.id} className="mr-2"><code>{d.id}</code> {d.name}</span>)}
            <br />
            Metrics: {(metrics.data ?? []).map((m) => <Tag key={m.name}>{m.name}</Tag>)}
          </div>
          <JsonEditor
            rows={18}
            initial={{
              name: `${ds.name} comparison`,
              dataset_id: ds.id,
              dataset_version: ds.latest_version,
              targets: refs.slice(0, 2).map((ref) => ({ label: ref.split('/')[1] ?? ref, model: ref, params: { temperature: 0, max_tokens: 256 } })),
              metrics: [{ name: 'exact_match', config: {} }],
              repetitions: 1,
              concurrency: 4,
              max_cost_usd: '1.00',
            }}
            submitLabel="Start run"
            busy={create.isPending}
            error={create.error}
            onSubmit={(v) => create.mutate(v)}
          />
        </div>
      )}
    </Modal>
  )
}

export function EvalRunDetailPage() {
  const { runId } = useParams()
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId } = useCurrentProject()
  const run = useQuery({
    queryKey: ['eval-run', orgId, projectId, runId],
    queryFn: () => api.get<EvalRun>(projectPath(orgId, projectId!, `/eval-runs/${runId}`)),
    enabled: Boolean(projectId && runId),
    refetchInterval: (q) => (q.state.data && ['queued', 'running'].includes(q.state.data.status) ? 2000 : false),
  })
  const cancel = useAction(
    () => api.post(projectPath(orgId, projectId!, `/eval-runs/${runId}/cancel`)),
    [['eval-run', orgId, projectId, runId], ['eval-runs', orgId, projectId]],
  )
  const r = run.data
  if (run.isError) return <ErrorState error={run.error} />
  if (!r) return <Spinner />
  const active = r.status === 'queued' || r.status === 'running'
  return (
    <>
      <PageHeader
        title={r.name}
        description={<Link className="text-accent underline" to={{ pathname: '/eval-runs', search: location.search }}>← All runs</Link>}
        actions={
          <>
            {can('developer') && active && !r.cancel_requested && (
              <Button variant="danger" onClick={() => cancel.mutate(undefined)}>Cancel run</Button>
            )}
            <Link to={{ pathname: '/comparisons', search: `?run=${r.id}${location.search.replace('?', '&')}` }}>
              <Button variant="primary">Comparison report</Button>
            </Link>
          </>
        }
      />
      <FormError error={cancel.error} />
      <div className="grid gap-4 lg:grid-cols-3">
        <Card title="Run" className="lg:col-span-1">
          <KeyValue
            items={[
              ['Status', <RunStatus key="status" run={r} />],
              ['Progress', `${num(r.completed_pairs ?? 0)} / ${num(r.total_pairs)} pairs`],
              ['Cost', usd(r.cost_usd)],
              ['Max cost', usd((r.config.max_cost_usd as string | undefined) ?? null)],
              ['Repetitions', num((r.config.repetitions as number | undefined) ?? null)],
              ['Metrics', ((r.config.metrics as { name: string }[] | undefined) ?? []).map((m) => m.name).join(', ') || DASH],
              ['Dataset version', <code key="dsv" className="text-xs">{shortId(r.dataset_version_id)}</code>],
              ['Started', dt(r.started_at)],
              ['Finished', dt(r.finished_at)],
            ]}
          />
          {r.error && <div className="mt-3"><Notice tone="critical">{String(r.error.message ?? JSON.stringify(r.error))}</Notice></div>}
          {Object.keys(r.limitations).length > 0 && (
            <div className="mt-3 flex flex-col gap-2">
              {Object.entries(r.limitations).map(([k, v]) => (
                <Notice key={k} tone="warning"><strong>{k}</strong>: {typeof v === 'string' ? v : JSON.stringify(v)}</Notice>
              ))}
            </div>
          )}
        </Card>
        <Card title="Targets" className="lg:col-span-2">
          <DataTable
            dense
            rows={r.targets ?? []}
            rowKey={(t) => t.id}
            columns={[
              { key: 'l', header: 'Label', cell: (t) => <span className="font-medium">{t.label}</span> },
              { key: 'm', header: 'Model', cell: (t) => t.model },
              { key: 'pv', header: 'Prompt version', cell: (t) => (t.prompt_version_id ? <code className="text-xs">{shortId(t.prompt_version_id)}</code> : DASH) },
              { key: 'p', header: 'Params', cell: (t) => <code className="text-xs">{JSON.stringify(t.params)}</code> },
            ]}
          />
        </Card>
      </div>
      <div className="mt-4">
        <Results orgId={orgId} projectId={projectId!} run={r} />
      </div>
    </>
  )
}

function Results({ orgId, projectId, run }: { orgId: string; projectId: string; run: EvalRun }) {
  const results = useInfiniteQuery({
    queryKey: ['eval-results', orgId, run.id, run.completed_pairs],
    queryFn: ({ pageParam }) => api.get<Page<EvalResult>>(projectPath(orgId, projectId, `/eval-runs/${run.id}/results`), { limit: 100, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (p) => p.next_cursor ?? undefined,
  })
  const label = new Map((run.targets ?? []).map((t) => [t.id, t.label]))
  const rows = results.data?.pages.flatMap((p) => p.data) ?? []
  const metricNames = [...new Set(rows.flatMap((r) => Object.keys(r.scores)))]
  return (
    <Card title="Results" subtitle="One row per case × target × repetition. Model outputs are untrusted text and are shown as plain text.">
      {results.isError ? (
        <ErrorState error={results.error} />
      ) : results.isPending ? (
        <Spinner />
      ) : (
        <>
          <DataTable
            dense
            rows={rows}
            rowKey={(r) => r.id}
            empty="No results yet."
            columns={[
              { key: 't', header: 'Target', cell: (r) => label.get(r.target_id) ?? shortId(r.target_id) },
              { key: 'c', header: 'Case', cell: (r) => <code className="text-xs">{shortId(r.case_id)}</code> },
              {
                key: 'o',
                header: 'Output',
                className: 'max-w-md',
                cell: (r) =>
                  r.error ? (
                    <StatusPill tone="critical">{String(r.error.code ?? r.error.type ?? 'error')}</StatusPill>
                  ) : (
                    <span className="line-clamp-2 break-words text-xs">{String((r.output?.content as string | undefined) ?? '')}</span>
                  ),
              },
              ...metricNames.map((m) => ({
                key: `m-${m}`,
                header: m,
                numeric: true,
                cell: (r: EvalResult) => {
                  const s = r.scores[m]
                  if (!s) return DASH
                  if (s.passed !== undefined && s.passed !== null) return s.passed ? 'pass' : 'fail'
                  return s.value === null || s.value === undefined ? DASH : Number(s.value).toFixed(3)
                },
              })),
              { key: 'l', header: 'Latency', numeric: true, cell: (r) => ms(r.latency_ms) },
              { key: 'k', header: 'Cost', numeric: true, cell: (r) => usd(r.cost_usd) },
            ]}
          />
          <LoadMore hasMore={results.hasNextPage} loading={results.isFetchingNextPage} onClick={() => void results.fetchNextPage()} />
        </>
      )}
    </Card>
  )
}

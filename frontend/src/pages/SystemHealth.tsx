import { useQuery } from '@tanstack/react-query'

import { DataTable } from '../components/DataTable'
import { StatTile } from '../components/StatTile'
import { Card, ErrorState, KeyValue, PageHeader, Spinner, StatusPill } from '../components/ui'
import type { Tone } from '../components/ui'
import { availabilityTone } from '../lib/domain'
import { DASH, ago, ms, num, pct } from '../lib/format'
import { api } from '../services/api'
import type { SystemHealth } from '../types/api'

const OVERALL: Record<SystemHealth['status'], [Tone, string]> = {
  ready: ['good', 'Ready'],
  degraded: ['warning', 'Degraded — Redis unavailable, serving with fallbacks'],
  not_ready: ['critical', 'Not ready — database unavailable or schema behind'],
}
const CIRCUIT: Record<string, [Tone, string]> = {
  closed: ['good', 'closed'],
  half_open: ['warning', 'half-open (probing)'],
  open: ['critical', 'open (skipped by routing)'],
}

function checkTone(status: string): Tone {
  return status === 'ok' ? 'good' : status === 'behind' ? 'warning' : 'critical'
}

export function SystemHealthPage() {
  const health = useQuery({
    queryKey: ['system-health'],
    queryFn: () => api.get<SystemHealth>('/admin/v1/system/health'),
    refetchInterval: 10_000,
  })
  const h = health.data
  return (
    <>
      <PageHeader
        title="System health"
        description="Live state of this deployment, refreshed every 10 seconds: dependencies, circuit breakers with the router's rolling per-model statistics, and the background job queue."
      />
      {health.isError ? (
        <ErrorState error={health.error} retry={() => void health.refetch()} />
      ) : !h ? (
        <Spinner />
      ) : (
        <div className="grid gap-4">
          <div className="flex items-center gap-3">
            <StatusPill tone={OVERALL[h.status][0]}>{OVERALL[h.status][1]}</StatusPill>
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <Card title="Dependencies">
              <KeyValue
                items={Object.entries(h.checks).map(([name, c]) => [
                  name.replaceAll('_', ' '),
                  name === 'providers' ? (
                    <span>configured: {((c.configured as string[] | undefined) ?? []).join(', ') || 'none'}</span>
                  ) : name === 'semantic_cache' ? (
                    <span>embedder {String(c.embedder ?? DASH)}</span>
                  ) : name === 'migrations' ? (
                    <span className="flex items-center gap-2">
                      <StatusPill tone={checkTone(c.status)}>{c.status}</StatusPill>
                      <code className="text-xs">{String(c.current)}</code>
                    </span>
                  ) : (
                    <StatusPill tone={checkTone(c.status)}>{c.status === 'ok' ? 'ok' : String(c.error ?? c.status)}</StatusPill>
                  ),
                ])}
              />
            </Card>
            <Card title="Job queue" subtitle="Evaluation runs, scheduled maintenance and experiment expiry">
              <div className="grid grid-cols-3 gap-3">
                <StatTile label="Queued" value={num(h.jobs.queued + h.jobs.retry)} note={h.jobs.retry ? `${num(h.jobs.retry)} awaiting retry` : undefined} />
                <StatTile label="Running" value={num(h.jobs.running)} />
                <StatTile label="Oldest due" value={h.jobs.oldest_due_age_s === null ? DASH : `${Math.round(h.jobs.oldest_due_age_s)} s`} note="A growing value means no worker is consuming" />
              </div>
              <p className="mt-3 text-xs text-ink-2">
                Last 24 h: {num(h.jobs.last_24h.succeeded)} succeeded · {num(h.jobs.last_24h.failed)} failed · {num(h.jobs.last_24h.cancelled)} cancelled
              </p>
            </Card>
          </div>
          <Card title="Models" subtitle={`Rolling window: last ${h.models[0]?.window_minutes ?? 5} minutes of calls seen by the router (from Redis).`}>
            <DataTable
              rows={h.models}
              rowKey={(m) => m.ref}
              columns={[
                { key: 'r', header: 'Model', cell: (m) => <span className="font-medium">{m.ref}</span> },
                {
                  key: 'a',
                  header: 'Routable',
                  cell: (m) =>
                    m.status !== 'active' ? (
                      <StatusPill tone="neutral">model {m.status}</StatusPill>
                    ) : !m.provider_enabled ? (
                      <StatusPill tone="neutral">provider disabled</StatusPill>
                    ) : !m.provider_configured ? (
                      <StatusPill tone="neutral">no credentials</StatusPill>
                    ) : (
                      <StatusPill tone="good">yes</StatusPill>
                    ),
                },
                { key: 'c', header: 'Circuit', cell: (m) => <StatusPill tone={CIRCUIT[m.circuit]?.[0] ?? 'neutral'}>{CIRCUIT[m.circuit]?.[1] ?? m.circuit}</StatusPill> },
                { key: 'n', header: 'Calls', numeric: true, cell: (m) => num(m.calls) },
                {
                  key: 's',
                  header: 'Success rate',
                  cell: (m) => (m.success_rate === null ? DASH : <StatusPill tone={availabilityTone(m.success_rate)}>{pct(m.success_rate, 1)}</StatusPill>),
                },
                { key: 'p50', header: 'P50', numeric: true, cell: (m) => ms(m.latency_p50_ms) },
                { key: 'p95', header: 'P95', numeric: true, cell: (m) => ms(m.latency_p95_ms) },
              ]}
            />
          </Card>
          <Card title="Jobs by kind (last 24 h)">
            <DataTable
              rows={h.jobs.by_kind}
              rowKey={(k) => k.kind}
              empty="No jobs finished in the last 24 hours. Is the worker running?"
              columns={[
                { key: 'k', header: 'Kind', cell: (k) => <code className="text-xs">{k.kind}</code> },
                { key: 's', header: 'Succeeded', numeric: true, cell: (k) => num(k.succeeded) },
                { key: 'f', header: 'Failed', numeric: true, cell: (k) => num(k.failed) },
                { key: 'l', header: 'Last finished', cell: (k) => ago(k.last_finished_at) },
              ]}
            />
          </Card>
          {h.jobs.recent_failures && (
            <Card title="Recent job failures" subtitle="Platform administrators only">
              <DataTable
                dense
                rows={h.jobs.recent_failures}
                rowKey={(f) => f.id}
                empty="No failed jobs."
                columns={[
                  { key: 'k', header: 'Kind', cell: (f) => <code className="text-xs">{f.kind}</code> },
                  { key: 'a', header: 'Attempts', numeric: true, cell: (f) => num(f.attempts) },
                  { key: 't', header: 'Finished', cell: (f) => ago(f.finished_at) },
                  { key: 'e', header: 'Last error', cell: (f) => <span className="break-all text-xs">{f.last_error ?? DASH}</span> },
                ]}
              />
            </Card>
          )}
        </div>
      )}
    </>
  )
}

import { useQueries, useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { JsonEditor } from '../components/JsonEditor'
import {
  Button,
  Card,
  Checkbox,
  ErrorState,
  Field,
  FormError,
  Input,
  Modal,
  PageHeader,
  Select,
  Spinner,
  StatusPill,
} from '../components/ui'
import { Meter } from '../features/charts/Charts'
import { orgPath, useProjects } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { DASH, num, pct, shortId, usd } from '../lib/format'
import { api } from '../services/api'
import type { Budget, BudgetStatus, Limit } from '../types/api'

export function BudgetsPage() {
  return (
    <>
      <PageHeader
        title="Budgets & limits"
        description="Budgets cap estimated spend per period: a request reserves its maximum possible cost before the provider call and settles the actual cost after. Rate limits cap requests, tokens and concurrency."
      />
      <div className="grid gap-4">
        <Budgets />
        <Limits />
      </div>
    </>
  )
}

function Budgets() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const projects = useProjects(orgId)
  const budgets = useQuery({ queryKey: ['budgets', orgId], queryFn: () => api.get<Budget[]>(orgPath(orgId, '/budgets')) })
  const statuses = useQueries({
    queries: (budgets.data ?? []).map((b) => ({
      queryKey: ['budget-status', orgId, b.id],
      queryFn: () => api.get<BudgetStatus>(orgPath(orgId, `/budgets/${b.id}/status`)),
      refetchInterval: 30_000,
    })),
  })
  const statusOf = new Map(statuses.flatMap((s) => (s.data ? [[s.data.budget.id, s.data] as const] : [])))
  const [creating, setCreating] = useState(false)
  const remove = useAction((id: string) => api.del(orgPath(orgId, `/budgets/${id}`)), [['budgets', orgId]])
  const toggle = useAction(
    (b: Budget) => api.patch(orgPath(orgId, `/budgets/${b.id}`), { enabled: !b.enabled }),
    [['budgets', orgId], ['budget-status', orgId]],
  )
  const scopeName = (b: Budget) => {
    if (b.scope_type === 'organization') return 'Organization'
    if (b.scope_type === 'project') return `Project · ${projects.data?.find((p) => p.id === b.scope_id)?.name ?? shortId(b.scope_id)}`
    return `API key · …${shortId(b.scope_id)}`
  }

  return (
    <Card
      title="Budgets"
      subtitle="Spend and remaining amount for the current period. Status refreshes every 30 seconds."
      actions={can('admin') && <Button size="sm" variant="primary" onClick={() => setCreating(true)}>New budget</Button>}
    >
      {budgets.isError ? (
        <ErrorState error={budgets.error} />
      ) : budgets.isPending ? (
        <Spinner />
      ) : (
        <DataTable
          rows={budgets.data}
          rowKey={(b) => b.id}
          empty="No budgets. Without one, spend is unbounded (rate limits still apply)."
          columns={[
            { key: 'n', header: 'Budget', cell: (b) => <div><div className="font-medium">{b.name ?? `${b.period} budget`}</div><div className="text-xs text-ink-2">{scopeName(b)}</div></div> },
            { key: 'p', header: 'Period', cell: (b) => b.period },
            { key: 'l', header: 'Limit', numeric: true, cell: (b) => usd(b.limit_usd) },
            {
              key: 'u',
              header: 'Used',
              cell: (b) => {
                const s = statusOf.get(b.id)
                if (!s) return DASH
                const ratio = Number(s.used_ratio)
                return (
                  <div className="w-44">
                    <Meter ratio={ratio} label={`${b.name ?? 'Budget'} used`} />
                    <div className="mt-1 text-xs text-ink-2 tabular">
                      {usd(s.spent_usd)} spent{s.reserved_usd && Number(s.reserved_usd) > 0 ? ` + ${usd(s.reserved_usd)} reserved` : ''} · {pct(ratio)}
                    </div>
                  </div>
                )
              },
            },
            { key: 'r', header: 'Remaining', numeric: true, cell: (b) => usd(statusOf.get(b.id)?.remaining_usd ?? null) },
            {
              key: 'm',
              header: 'Mode',
              cell: (b) =>
                !b.enabled ? (
                  <StatusPill tone="neutral">disabled</StatusPill>
                ) : b.hard_limit ? (
                  Number(statusOf.get(b.id)?.used_ratio ?? 0) >= 1 ? (
                    <StatusPill tone="critical">exhausted · blocking</StatusPill>
                  ) : (
                    <StatusPill tone="good">hard limit</StatusPill>
                  )
                ) : (
                  <StatusPill tone="info">warn only</StatusPill>
                ),
            },
            { key: 'w', header: 'Warn at', cell: (b) => b.warn_thresholds.map((t) => pct(Number(t), 0)).join(', ') || DASH },
            {
              key: 'a',
              header: '',
              cell: (b) =>
                can('admin') ? (
                  <div className="flex justify-end gap-2">
                    <Button size="sm" onClick={() => toggle.mutate(b)}>{b.enabled ? 'Disable' : 'Enable'}</Button>
                    <Button size="sm" variant="danger" onClick={() => { if (confirm('Delete this budget?')) remove.mutate(b.id) }}>Delete</Button>
                  </div>
                ) : null,
            },
          ]}
        />
      )}
      <FormError error={remove.error ?? toggle.error} />
      <BudgetForm open={creating} onClose={() => setCreating(false)} />
    </Card>
  )
}

function BudgetForm({ open, onClose }: { open: boolean; onClose: () => void }) {
  const orgId = useOrgId()
  const projects = useProjects(orgId)
  const [name, setName] = useState('')
  const [scopeType, setScopeType] = useState<'organization' | 'project'>('organization')
  const [scopeId, setScopeId] = useState('')
  const [period, setPeriod] = useState<'daily' | 'monthly' | 'total'>('monthly')
  const [limit, setLimit] = useState('100')
  const [warn, setWarn] = useState('0.5, 0.8')
  const [hard, setHard] = useState(true)
  const create = useAction(
    () =>
      api.post(orgPath(orgId, '/budgets'), {
        name: name || null,
        scope_type: scopeType,
        scope_id: scopeType === 'project' ? scopeId || projects.data?.[0]?.id : null,
        period,
        limit_usd: limit,
        warn_thresholds: warn.split(',').map((s) => s.trim()).filter(Boolean),
        hard_limit: hard,
      }),
    [['budgets', orgId]],
    onClose,
  )
  return (
    <Modal
      open={open}
      title="New budget"
      onClose={onClose}
      footer={<><Button onClick={onClose}>Cancel</Button><Button variant="primary" type="submit" form="budget-form" disabled={create.isPending}>Create</Button></>}
    >
      <form id="budget-form" className="grid grid-cols-2 gap-3" onSubmit={(e) => { e.preventDefault(); create.mutate(undefined) }}>
        <Field label="Name (optional)" className="col-span-2">{(id) => <Input id={id} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
        <Field label="Scope">
          {(id) => (
            <Select id={id} value={scopeType} onChange={(e) => setScopeType(e.target.value as 'organization' | 'project')}>
              <option value="organization">Organization</option>
              <option value="project">Project</option>
            </Select>
          )}
        </Field>
        <Field label="Project">
          {(id) => (
            <Select id={id} disabled={scopeType !== 'project'} value={scopeId} onChange={(e) => setScopeId(e.target.value)}>
              {(projects.data ?? []).map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </Select>
          )}
        </Field>
        <Field label="Period">
          {(id) => (
            <Select id={id} value={period} onChange={(e) => setPeriod(e.target.value as typeof period)}>
              <option value="daily">Daily (UTC)</option>
              <option value="monthly">Monthly (UTC)</option>
              <option value="total">Total</option>
            </Select>
          )}
        </Field>
        <Field label="Limit (USD)">{(id) => <Input id={id} inputMode="decimal" required value={limit} onChange={(e) => setLimit(e.target.value)} />}</Field>
        <Field label="Warning thresholds (fractions)" hint="Each crossing is recorded once per period." className="col-span-2">
          {(id) => <Input id={id} value={warn} onChange={(e) => setWarn(e.target.value)} />}
        </Field>
        <div className="col-span-2"><Checkbox label="Hard limit — reject requests once the budget is spent" checked={hard} onChange={setHard} /></div>
        <div className="col-span-2"><FormError error={create.error} /></div>
      </form>
    </Modal>
  )
}

function Limits() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const limits = useQuery({ queryKey: ['limits', orgId], queryFn: () => api.get<Limit[]>(orgPath(orgId, '/limits')) })
  const [editing, setEditing] = useState(false)
  const save = useAction((body: unknown) => api.put(orgPath(orgId, '/limits'), body), [['limits', orgId]], () => setEditing(false))
  const cell = (v: number | null) => (v === null ? 'unlimited' : num(v))
  return (
    <Card
      title="Rate limits"
      subtitle="Enforced in Redis with a sliding window. The tightest applicable limit wins."
      actions={can('admin') && <Button size="sm" onClick={() => setEditing(true)}>Edit limits</Button>}
    >
      {limits.isError ? (
        <ErrorState error={limits.error} />
      ) : limits.isPending ? (
        <Spinner />
      ) : (
        <DataTable
          rows={limits.data}
          rowKey={(l) => l.id}
          empty="No organization limits; the platform defaults apply."
          columns={[
            { key: 's', header: 'Scope', cell: (l) => `${l.scope_type}${l.scope_id ? ` · …${shortId(l.scope_id)}` : ''}` },
            { key: 'rpm', header: 'Requests / min', numeric: true, cell: (l) => cell(l.rpm) },
            { key: 'tpm', header: 'Tokens / min', numeric: true, cell: (l) => cell(l.tpm) },
            { key: 'c', header: 'Concurrent', numeric: true, cell: (l) => cell(l.max_concurrent) },
            { key: 'd', header: 'Tokens / day', numeric: true, cell: (l) => cell(l.daily_tokens) },
            { key: 'm', header: 'Tokens / month', numeric: true, cell: (l) => cell(l.monthly_tokens) },
          ]}
        />
      )}
      <Modal open={editing} title="Edit rate limits" onClose={() => setEditing(false)} wide>
        <p className="mb-2 text-xs text-ink-2">
          This replaces the organization&apos;s full set of limits. Scopes: organization, project, api_key, end_user (scope_id is the
          project or key id; omit it for a per-end-user default). null means unlimited.
        </p>
        {limits.data && (
          <JsonEditor
            initial={{
              limits: limits.data.map((l) => ({
                scope_type: l.scope_type,
                scope_id: l.scope_id,
                rpm: l.rpm,
                tpm: l.tpm,
                max_concurrent: l.max_concurrent,
                daily_tokens: l.daily_tokens,
                monthly_tokens: l.monthly_tokens,
              })),
            }}
            busy={save.isPending}
            error={save.error}
            onSubmit={(v) => save.mutate(v)}
          />
        )}
      </Modal>
    </Card>
  )
}

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { JsonEditor } from '../components/JsonEditor'
import {
  Button,
  Card,
  ErrorState,
  Field,
  FormError,
  Input,
  KeyValue,
  Modal,
  Notice,
  PageHeader,
  Select,
  Spinner,
  StatusPill,
  Tabs,
  Tag,
} from '../components/ui'
import { orgPath, useModels, useProjects } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { DASH, dt, usd } from '../lib/format'
import { api } from '../services/api'
import type { AccessPolicy, RoutingDecision, RoutingPolicy } from '../types/api'

type Tab = 'policies' | 'access' | 'simulate' | 'platform'

const NEW_POLICY = {
  name: 'cheap-first',
  description: 'Lowest estimated cost among the candidates, fall back on failure',
  project_id: null,
  strategy: 'lowest_cost',
  candidates: [{ model: 'mock/echo' }, { model: 'mock/lorem' }],
  constraints: { max_cost_usd: null, max_latency_ms: null },
  fallback: { enabled: true, max_candidates: 3 },
  retry: {},
  allow_client_override: true,
  enabled: true,
}

function policyBody(p: RoutingPolicy) {
  return {
    name: p.name,
    description: p.description,
    project_id: p.project_id,
    strategy: p.strategy,
    candidates: p.candidates,
    constraints: p.constraints,
    fallback: p.fallback,
    retry: p.retry,
    allow_client_override: p.allow_client_override,
    enabled: p.enabled,
  }
}

export function RoutingPage() {
  const { isPlatformAdmin } = useOrg()
  const [tab, setTab] = useState<Tab>('policies')
  const tabs: { id: Tab; label: string }[] = [
    { id: 'policies', label: 'Organization policies' },
    { id: 'access', label: 'Access policy' },
    { id: 'simulate', label: 'Simulate' },
  ]
  if (isPlatformAdmin) tabs.push({ id: 'platform', label: 'Platform defaults' })
  return (
    <>
      <PageHeader
        title="Routing policies"
        description="Deterministic routing: a policy names candidate models and a strategy; the router filters by access policy, capability, limits and circuit state, then orders what remains. Every decision is explained in the request log."
      />
      <Tabs tabs={tabs} value={tab} onChange={setTab} />
      {tab === 'policies' && <PolicyList scope="org" />}
      {tab === 'access' && <AccessPolicyEditor />}
      {tab === 'simulate' && <Simulator />}
      {tab === 'platform' && <PolicyList scope="platform" />}
    </>
  )
}

function PolicyList({ scope }: { scope: 'org' | 'platform' }) {
  const orgId = useOrgId()
  const { can } = useOrg()
  const projects = useProjects(orgId)
  const base = scope === 'org' ? orgPath(orgId, '/routing-policies') : '/admin/v1/routing-policies'
  const key = ['routing-policies', scope, scope === 'org' ? orgId : null]
  const policies = useQuery({ queryKey: key, queryFn: () => api.get<RoutingPolicy[]>(base) })
  const [editing, setEditing] = useState<RoutingPolicy | 'new' | null>(null)
  const save = useAction(
    (body: unknown) =>
      editing === 'new' ? api.post(base, body) : api.put(`${base}/${(editing as RoutingPolicy).id}`, body),
    [key],
    () => setEditing(null),
  )
  const remove = useAction((id: string) => api.del(`${base}/${id}`), [key])
  const canEdit = scope === 'platform' || can('admin')
  const projectName = (id: string | null) =>
    id ? (projects.data?.find((p) => p.id === id)?.name ?? id) : scope === 'org' ? 'All projects' : 'All tenants'

  return (
    <Card
      title={scope === 'org' ? 'Policies for this organization' : 'Platform default policies'}
      subtitle="A project policy overrides the organization policy, which overrides the platform default."
      actions={canEdit && <Button variant="primary" size="sm" onClick={() => setEditing('new')}>New policy</Button>}
    >
      {policies.isError ? (
        <ErrorState error={policies.error} />
      ) : policies.isPending ? (
        <Spinner />
      ) : (
        <DataTable
          rows={policies.data}
          rowKey={(p) => p.id}
          empty="No policies; requests route to the model they name (explicit routing)."
          columns={[
            { key: 'n', header: 'Name', cell: (p) => <span className="font-medium">{p.name}</span> },
            { key: 'sc', header: 'Applies to', cell: (p) => projectName(p.project_id) },
            { key: 's', header: 'Strategy', cell: (p) => <Tag>{p.strategy}</Tag> },
            { key: 'c', header: 'Candidates', cell: (p) => p.candidates.map((c) => c.model).join(', ') },
            { key: 'e', header: 'State', cell: (p) => (p.enabled ? <StatusPill tone="good">enabled</StatusPill> : <StatusPill tone="neutral">disabled</StatusPill>) },
            { key: 'v', header: 'Version', numeric: true, cell: (p) => `v${p.version}` },
            { key: 'u', header: 'Updated', cell: (p) => dt(p.updated_at) },
            {
              key: 'a',
              header: '',
              cell: (p) =>
                canEdit ? (
                  <div className="flex justify-end gap-2">
                    <Button size="sm" onClick={() => setEditing(p)}>Edit</Button>
                    <Button
                      size="sm"
                      variant="danger"
                      onClick={() => {
                        if (confirm(`Delete policy ${p.name}?`)) remove.mutate(p.id)
                      }}
                    >
                      Delete
                    </Button>
                  </div>
                ) : null,
            },
          ]}
        />
      )}
      <FormError error={remove.error} />
      <Modal open={editing !== null} title={editing === 'new' ? 'New routing policy' : 'Edit routing policy'} onClose={() => setEditing(null)} wide>
        {editing !== null && (
          <>
            <p className="mb-2 text-xs text-ink-2">
              Strategies: explicit, priority, lowest_cost, lowest_latency, availability, capability, weighted. Candidates use
              <code> provider/model</code> refs; set <code>project_id</code> to scope a policy to one project.
            </p>
            <JsonEditor
              key={editing === 'new' ? 'new' : editing.id}
              initial={editing === 'new' ? { ...NEW_POLICY, project_id: scope === 'org' ? null : undefined } : policyBody(editing)}
              busy={save.isPending}
              error={save.error}
              onSubmit={(v) => save.mutate(v)}
            />
          </>
        )}
      </Modal>
    </Card>
  )
}

function AccessPolicyEditor() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const policy = useQuery({
    queryKey: ['access-policy', orgId],
    queryFn: () => api.get<AccessPolicy>(orgPath(orgId, '/access-policy')),
  })
  const save = useAction((body: unknown) => api.put(orgPath(orgId, '/access-policy'), body), [['access-policy', orgId]])
  if (policy.isError) return <ErrorState error={policy.error} />
  if (!policy.data) return <Spinner />
  const p = policy.data
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card title="Effective organization access policy">
        <KeyValue
          items={[
            ['Allowed providers', p.allowed_providers?.join(', ') ?? 'all'],
            ['Denied providers', p.denied_providers?.join(', ') || DASH],
            ['Allowed models', p.allowed_models?.join(', ') ?? 'all'],
            ['Denied models', p.denied_models?.join(', ') || DASH],
            ['Cross-provider fallback', p.allow_cross_provider_fallback ? 'allowed' : 'denied'],
            ['Max cost per request', usd(p.max_cost_per_request_usd ?? null)],
            ['Last updated', dt(p.updated_at ?? null)],
          ]}
        />
        <p className="mt-3 text-xs text-ink-2">
          Routing and fallback never select a model this policy excludes. Project-level policies (API) can narrow it further.
        </p>
      </Card>
      {can('admin') && (
        <Card title="Edit">
          <JsonEditor
            rows={12}
            initial={{
              allowed_providers: p.allowed_providers ?? null,
              denied_providers: p.denied_providers ?? [],
              allowed_models: p.allowed_models ?? null,
              denied_models: p.denied_models ?? [],
              allow_cross_provider_fallback: p.allow_cross_provider_fallback ?? true,
              max_cost_per_request_usd: p.max_cost_per_request_usd ?? null,
            }}
            busy={save.isPending}
            error={save.error}
            onSubmit={(v) => save.mutate(v)}
          />
        </Card>
      )}
    </div>
  )
}

function Simulator() {
  const orgId = useOrgId()
  const projects = useProjects(orgId)
  const models = useModels()
  const [project, setProject] = useState('')
  const [model, setModel] = useState('')
  const [maxTokens, setMaxTokens] = useState('256')
  const [prompt, setPrompt] = useState('Summarize the incident report in three bullet points.')
  const simulate = useAction(
    () =>
      api.post<{ decision: RoutingDecision }>(orgPath(orgId, '/routing/simulate'), {
        project_id: project || projects.data?.[0]?.id,
        request: {
          model: model || models.data?.[0]?.ref,
          max_tokens: maxTokens ? Number(maxTokens) : null,
          messages: [{ role: 'user', content: prompt }],
        },
      }),
    [],
  )
  const d = simulate.data?.decision
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card title="Sample request" subtitle="No provider is called and nothing is billed.">
        <form
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            simulate.mutate(undefined)
          }}
        >
          <Field label="Project">
            {(id) => (
              <Select id={id} value={project} onChange={(e) => setProject(e.target.value)}>
                {(projects.data ?? []).map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Requested model">
            {(id) => (
              <Select id={id} value={model} onChange={(e) => setModel(e.target.value)}>
                {(models.data ?? []).map((m) => (
                  <option key={m.id} value={m.ref}>{m.ref}</option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="max_tokens">
            {(id) => <Input id={id} type="number" min={1} value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} />}
          </Field>
          <Field label="User message (used for token estimation only)">
            {(id) => <Input id={id} value={prompt} onChange={(e) => setPrompt(e.target.value)} />}
          </Field>
          <FormError error={simulate.error} />
          <div><Button type="submit" variant="primary" disabled={simulate.isPending}>Simulate</Button></div>
        </form>
      </Card>
      <Card title="Decision">
        {!d ? (
          <p className="text-sm text-ink-2">Run a simulation to see which model would serve the request and why.</p>
        ) : (
          <div className="flex flex-col gap-3">
            <Notice tone="info">{d.explanation}</Notice>
            <KeyValue items={[['Policy', d.policy], ['Strategy', d.strategy]]} />
            <DataTable
              dense
              rows={d.candidates ?? []}
              rowKey={(c) => c.model}
              caption="Eligible candidates in order"
              columns={[
                { key: 'i', header: 'Order', cell: (c) => (d.candidates ?? []).indexOf(c) + 1 },
                { key: 'm', header: 'Model', cell: (c) => c.model },
                { key: 'c', header: 'Est. max cost', numeric: true, cell: (c) => usd(c.est_cost_usd ?? null, { precise: true }) },
              ]}
            />
            {(d.rejected ?? []).length > 0 && (
              <DataTable
                dense
                rows={d.rejected ?? []}
                rowKey={(r) => r.model + r.reason}
                caption="Rejected"
                columns={[
                  { key: 'm', header: 'Rejected model', cell: (r) => r.model },
                  { key: 'r', header: 'Reason', cell: (r) => <Tag>{r.reason}</Tag> },
                  { key: 'd', header: 'Detail', cell: (r) => r.detail ?? DASH },
                ]}
              />
            )}
          </div>
        )}
      </Card>
    </div>
  )
}

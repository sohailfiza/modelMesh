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
  Textarea,
} from '../components/ui'
import type { Tone } from '../components/ui'
import { projectPath, useModels } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { placeholders } from '../lib/domain'
import { DASH, dt, ms, usd } from '../lib/format'
import { api } from '../services/api'
import type { Prompt, PromptLabel, PromptTestResult, PromptVersion } from '../types/api'

const VERSION_TONE: Record<string, Tone> = { draft: 'neutral', published: 'good', archived: 'neutral' }

export function PromptsPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId, none } = useCurrentProject()
  const [creating, setCreating] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const key = ['prompts', orgId, projectId]
  const prompts = useQuery({
    queryKey: key,
    queryFn: () => api.get<Prompt[]>(projectPath(orgId, projectId!, '/prompts')),
    enabled: Boolean(projectId),
  })
  const create = useAction(
    () => api.post<Prompt>(projectPath(orgId, projectId!, '/prompts'), { name, description: description || null }),
    [key],
    (p) => {
      setCreating(false)
      setName('')
      setOpen(p.id)
    },
  )
  return (
    <>
      <PageHeader
        title="Prompt management"
        description="Versioned prompt templates. Published versions are immutable; labels (such as production) point at a version, and rolling back moves the label. The gateway records the version used by every request."
        actions={
          <>
            <ProjectPicker />
            {can('developer') && projectId && <Button variant="primary" onClick={() => setCreating(true)}>New prompt</Button>}
          </>
        }
      />
      {none ? (
        <EmptyState title="No projects yet">Create a project first.</EmptyState>
      ) : (
        <Card bodyClassName="p-2">
          {prompts.isError ? (
            <ErrorState error={prompts.error} />
          ) : !prompts.data ? (
            <Spinner />
          ) : (
            <DataTable
              rows={prompts.data}
              rowKey={(p) => p.id}
              onRowClick={(p) => setOpen(p.id)}
              empty="No prompts in this project."
              columns={[
                { key: 'n', header: 'Name', cell: (p) => <code className="font-medium">{p.name}</code> },
                { key: 'd', header: 'Description', cell: (p) => p.description ?? DASH },
                { key: 'l', header: 'Labels', cell: (p) => <div className="flex flex-wrap gap-1">{Object.entries(p.labels ?? {}).map(([l, v]) => <Tag key={l}>{l} → v{v}</Tag>)}</div> },
                { key: 'v', header: 'Latest version', numeric: true, cell: (p) => (p.latest_version ? `v${p.latest_version}` : 'none') },
                { key: 'u', header: 'Updated', cell: (p) => dt(p.updated_at) },
              ]}
            />
          )}
        </Card>
      )}
      <Modal
        open={creating}
        title="New prompt"
        onClose={() => setCreating(false)}
        footer={<><Button onClick={() => setCreating(false)}>Cancel</Button><Button variant="primary" type="submit" form="prompt-form" disabled={create.isPending}>Create</Button></>}
      >
        <form id="prompt-form" className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); create.mutate(undefined) }}>
          <Field label="Name" hint="Used by clients: modelmesh.prompt.name. Letters, digits, - _ . /">
            {(id) => <Input id={id} required value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <Field label="Description (optional)">{(id) => <Input id={id} value={description} onChange={(e) => setDescription(e.target.value)} />}</Field>
          <FormError error={create.error} />
        </form>
      </Modal>
      {projectId && <PromptModal orgId={orgId} projectId={projectId} id={open} onClose={() => setOpen(null)} canEdit={can('developer')} />}
    </>
  )
}

function PromptModal({ orgId, projectId, id, onClose, canEdit }: { orgId: string; projectId: string; id: string | null; onClose: () => void; canEdit: boolean }) {
  const base = projectPath(orgId, projectId, `/prompts/${id}`)
  const versions = useQuery({ queryKey: ['prompt-versions', id], queryFn: () => api.get<PromptVersion[]>(`${base}/versions`), enabled: Boolean(id) })
  const labels = useQuery({ queryKey: ['prompt-labels', id], queryFn: () => api.get<PromptLabel[]>(`${base}/labels`), enabled: Boolean(id) })
  const [tab, setTab] = useState<'versions' | 'new' | 'test'>('versions')
  const [selected, setSelected] = useState<number | null>(null)
  const invalidate = [['prompt-versions', id], ['prompt-labels', id], ['prompts', orgId, projectId]]
  const createVersion = useAction((body: unknown) => api.post<PromptVersion>(`${base}/versions`, body), invalidate, (v) => {
    setSelected(v.version)
    setTab('versions')
  })
  const publish = useAction((v: { version: number; label: string | null }) => api.post(`${base}/versions/${v.version}/publish`, { label: v.label }), invalidate)
  const archive = useAction((version: number) => api.post(`${base}/versions/${version}/archive`), invalidate)
  const setLabel = useAction((v: { label: string; version: number }) => api.put(`${base}/labels/${v.label}`, { version: v.version }), invalidate)
  const list = [...(versions.data ?? [])].sort((a, b) => b.version - a.version)
  const current = list.find((v) => v.version === selected) ?? list[0]
  const labelsFor = (version: number) => (labels.data ?? []).filter((l) => l.version === version).map((l) => l.label)

  return (
    <Modal open={Boolean(id)} title="Prompt" onClose={() => { setSelected(null); setTab('versions'); onClose() }} wide>
      <Tabs
        tabs={[
          { id: 'versions', label: 'Versions' },
          ...(canEdit ? [{ id: 'new' as const, label: 'New version' }, { id: 'test' as const, label: 'Test' }] : []),
        ]}
        value={tab}
        onChange={setTab}
      />
      {versions.isError ? (
        <ErrorState error={versions.error} />
      ) : !versions.data ? (
        <Spinner />
      ) : tab === 'new' ? (
        <>
          <p className="mb-2 text-xs text-ink-2">
            Template messages use <code>{'{{ variable }}'}</code> placeholders; <code>variables</code> is a JSON Schema for them (defaults are
            applied). New versions start as drafts: test them, then publish.
          </p>
          <JsonEditor
            rows={18}
            initial={
              current
                ? { template: current.template, variables: current.variables, default_model: current.default_model, default_params: current.default_params, changelog: '' }
                : {
                    template: [
                      { role: 'system', content: 'You are a concise support assistant for {{ product }}.' },
                      { role: 'user', content: '{{ question }}' },
                    ],
                    variables: {
                      type: 'object',
                      properties: { product: { type: 'string', default: 'ModelMesh' }, question: { type: 'string' } },
                      required: ['question'],
                    },
                    default_model: 'mock/echo',
                    default_params: { temperature: 0.2, max_tokens: 256 },
                    changelog: 'First version',
                  }
            }
            submitLabel="Create draft"
            busy={createVersion.isPending}
            error={createVersion.error}
            onSubmit={(v) => createVersion.mutate(v)}
          />
        </>
      ) : tab === 'test' ? (
        current ? <PromptTester base={base} version={current} /> : <EmptyState title="No versions to test" />
      ) : list.length === 0 ? (
        <EmptyState title="No versions yet">Create the first version.</EmptyState>
      ) : (
        <div className="grid gap-4 md:grid-cols-[14rem_1fr]">
          <ul className="flex flex-col gap-1" aria-label="Versions">
            {list.map((v) => (
              <li key={v.id}>
                <button
                  type="button"
                  onClick={() => setSelected(v.version)}
                  className={`w-full rounded-md px-2 py-1.5 text-left text-sm ${current?.version === v.version ? 'bg-surface-2 font-medium' : 'hover:bg-surface-2'}`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span>v{v.version}</span>
                    <StatusPill tone={VERSION_TONE[v.status] ?? 'neutral'}>{v.status}</StatusPill>
                  </div>
                  <div className="mt-0.5 flex flex-wrap gap-1">{labelsFor(v.version).map((l) => <Tag key={l}>{l}</Tag>)}</div>
                </button>
              </li>
            ))}
          </ul>
          {current && (
            <div className="flex min-w-0 flex-col gap-4">
              <KeyValue
                items={[
                  ['Status', <StatusPill key="status" tone={VERSION_TONE[current.status] ?? 'neutral'}>{current.status}</StatusPill>],
                  ['Labels', labelsFor(current.version).join(', ') || DASH],
                  ['Default model', current.default_model ?? DASH],
                  ['Default params', <code key="params" className="text-xs">{JSON.stringify(current.default_params)}</code>],
                  ['Variables', placeholders(current.template).join(', ') || DASH],
                  ['Changelog', current.changelog ?? DASH],
                  ['Created / published', `${dt(current.created_at)} / ${dt(current.published_at)}`],
                ]}
              />
              <div className="flex flex-col gap-2">
                {current.template.map((m, i) => (
                  <div key={i} className="rounded-md border border-line">
                    <div className="border-b border-line px-3 py-1 text-xs font-medium text-ink-2">{m.role}</div>
                    <pre className="whitespace-pre-wrap break-words px-3 py-2 font-mono text-xs">{m.content}</pre>
                  </div>
                ))}
              </div>
              {canEdit && (
                <VersionActions
                  version={current}
                  labels={labels.data ?? []}
                  onPublish={(label) => publish.mutate({ version: current.version, label })}
                  onArchive={() => archive.mutate(current.version)}
                  onLabel={(label) => setLabel.mutate({ label, version: current.version })}
                />
              )}
              <FormError error={publish.error ?? archive.error ?? setLabel.error} />
            </div>
          )}
        </div>
      )}
    </Modal>
  )
}

function VersionActions({
  version,
  labels,
  onPublish,
  onArchive,
  onLabel,
}: {
  version: PromptVersion
  labels: PromptLabel[]
  onPublish: (label: string | null) => void
  onArchive: () => void
  onLabel: (label: string) => void
}) {
  const [label, setLabel] = useState('production')
  if (version.status === 'archived') return <Notice>Archived versions cannot be published or labelled.</Notice>
  const current = labels.find((l) => l.label === label)
  return (
    <div className="flex flex-wrap items-end gap-2 border-t border-line pt-3">
      <Field label="Label" className="w-44">
        {(id) => <Input id={id} value={label} onChange={(e) => setLabel(e.target.value)} />}
      </Field>
      {version.status === 'draft' ? (
        <Button variant="primary" onClick={() => onPublish(label || null)}>Publish{label ? ` as ${label}` : ''}</Button>
      ) : (
        <Button variant="primary" disabled={!label || current?.version === version.version} onClick={() => onLabel(label)}>
          {current ? `Move ${label}: v${current.version} → v${version.version}` : `Point ${label} here`}
        </Button>
      )}
      {version.status === 'published' && <Button variant="danger" onClick={onArchive}>Archive</Button>}
    </div>
  )
}

function PromptTester({ base, version }: { base: string; version: PromptVersion }) {
  const models = useModels()
  const names = placeholders(version.template)
  const [vars, setVars] = useState<Record<string, string>>({})
  const [model, setModel] = useState(version.default_model ?? '')
  const test = useAction(
    () => api.post<PromptTestResult>(`${base}/versions/${version.version}/test`, { variables: vars, model: model || null }),
    [],
  )
  const r = test.data
  return (
    <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); test.mutate(undefined) }}>
      <p className="text-sm text-ink-2">
        Runs v{version.version} ({version.status}) through the gateway with source <code>prompt_test</code>. Real-provider models are billed.
      </p>
      {names.map((n) => (
        <Field key={n} label={n}>
          {(id) => <Textarea id={id} rows={2} className="font-sans text-sm" value={vars[n] ?? ''} onChange={(e) => setVars({ ...vars, [n]: e.target.value })} />}
        </Field>
      ))}
      <Field label="Model">
        {(id) => (
          <Select id={id} value={model} onChange={(e) => setModel(e.target.value)}>
            <option value="">{version.default_model ? `Default (${version.default_model})` : 'Choose a model'}</option>
            {(models.data ?? []).map((m) => <option key={m.id} value={m.ref}>{m.ref}</option>)}
          </Select>
        )}
      </Field>
      <FormError error={test.error} />
      <div><Button type="submit" variant="primary" disabled={test.isPending}>{test.isPending ? 'Running…' : 'Run test'}</Button></div>
      {r && (
        <Card title="Response" subtitle={`${r.model} via ${r.provider} · ${ms(r.latency_ms)} · ${usd(r.cost_usd, { precise: true })} · ${r.finish_reason ?? 'no finish reason'}`}>
          <pre className="whitespace-pre-wrap break-words text-sm">{r.content}</pre>
        </Card>
      )}
    </form>
  )
}

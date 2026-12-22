import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable, LoadMore } from '../components/DataTable'
import { ProjectPicker } from '../components/FilterBar'
import {
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  FormError,
  Input,
  Modal,
  PageHeader,
  Select,
  Spinner,
  Textarea,
} from '../components/ui'
import { projectPath } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { parseJsonl } from '../lib/domain'
import { DASH, dt, num } from '../lib/format'
import { api } from '../services/api'
import type { Dataset, DatasetDetail, DatasetVersion, EvalCase, Page } from '../types/api'

const SAMPLE_JSONL = [
  '{"input": {"messages": [{"role": "user", "content": "What is the capital of France?"}]}, "reference": "Paris"}',
  '{"input": {"prompt": "2 + 2 ="}, "reference": "4"}',
].join('\n')

export function DatasetsPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId, none } = useCurrentProject()
  const [creating, setCreating] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [taskType, setTaskType] = useState('')
  const [description, setDescription] = useState('')
  const key = ['datasets', orgId, projectId]
  const datasets = useQuery({
    queryKey: key,
    queryFn: () => api.get<Dataset[]>(projectPath(orgId, projectId!, '/datasets')),
    enabled: Boolean(projectId),
  })
  const create = useAction(
    () => api.post<Dataset>(projectPath(orgId, projectId!, '/datasets'), { name, description: description || null, task_type: taskType || null }),
    [key],
    (d) => {
      setCreating(false)
      setName('')
      setOpen(d.id)
    },
  )

  return (
    <>
      <PageHeader
        title="Evaluation datasets"
        description="Datasets hold test cases. Each upload creates a new immutable version, so a run always points at exactly the cases it used."
        actions={
          <>
            <ProjectPicker />
            {can('developer') && projectId && <Button variant="primary" onClick={() => setCreating(true)}>New dataset</Button>}
          </>
        }
      />
      {none ? (
        <EmptyState title="No projects yet">Create a project first.</EmptyState>
      ) : (
        <Card bodyClassName="p-2">
          {datasets.isError ? (
            <ErrorState error={datasets.error} />
          ) : !datasets.data ? (
            <Spinner />
          ) : (
            <DataTable
              rows={datasets.data}
              rowKey={(d) => d.id}
              onRowClick={(d) => setOpen(d.id)}
              empty="No datasets in this project."
              columns={[
                { key: 'n', header: 'Name', cell: (d) => <span className="font-medium">{d.name}</span> },
                { key: 't', header: 'Task type', cell: (d) => d.task_type ?? DASH },
                { key: 'v', header: 'Latest version', numeric: true, cell: (d) => (d.latest_version ? `v${d.latest_version}` : 'none') },
                { key: 'd', header: 'Description', cell: (d) => d.description ?? DASH },
                { key: 'u', header: 'Updated', cell: (d) => dt(d.updated_at) },
              ]}
            />
          )}
        </Card>
      )}
      <Modal
        open={creating}
        title="New dataset"
        onClose={() => setCreating(false)}
        footer={<><Button onClick={() => setCreating(false)}>Cancel</Button><Button variant="primary" type="submit" form="ds-form" disabled={create.isPending}>Create</Button></>}
      >
        <form id="ds-form" className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); create.mutate(undefined) }}>
          <Field label="Name">{(id) => <Input id={id} required value={name} onChange={(e) => setName(e.target.value)} />}</Field>
          <Field label="Task type (optional)" hint="e.g. qa, extraction, classification">{(id) => <Input id={id} value={taskType} onChange={(e) => setTaskType(e.target.value)} />}</Field>
          <Field label="Description (optional)">{(id) => <Input id={id} value={description} onChange={(e) => setDescription(e.target.value)} />}</Field>
          <FormError error={create.error} />
        </form>
      </Modal>
      {projectId && <DatasetModal orgId={orgId} projectId={projectId} id={open} onClose={() => setOpen(null)} canEdit={can('developer')} />}
    </>
  )
}

function DatasetModal({ orgId, projectId, id, onClose, canEdit }: { orgId: string; projectId: string; id: string | null; onClose: () => void; canEdit: boolean }) {
  const key = ['dataset', orgId, projectId, id]
  const detail = useQuery({
    queryKey: key,
    queryFn: () => api.get<DatasetDetail>(projectPath(orgId, projectId, `/datasets/${id}`)),
    enabled: Boolean(id),
  })
  const [version, setVersion] = useState<number | null>(null)
  const [uploading, setUploading] = useState(false)
  const [jsonl, setJsonl] = useState(SAMPLE_JSONL)
  const [notes, setNotes] = useState('')
  const [parseError, setParseError] = useState<string | null>(null)
  const upload = useAction(
    (cases: unknown[]) => api.post<DatasetVersion>(projectPath(orgId, projectId, `/datasets/${id}/versions`), { cases, notes: notes || null }),
    [key, ['datasets', orgId, projectId]],
    (v) => {
      setUploading(false)
      setVersion(v.version)
    },
  )
  const d = detail.data
  const versions = [...(d?.versions ?? [])].sort((a, b) => b.version - a.version)
  const shown = version ?? versions[0]?.version ?? null

  return (
    <Modal open={Boolean(id)} title={d?.name ?? 'Dataset'} onClose={() => { setVersion(null); setUploading(false); onClose() }} wide>
      {detail.isError ? (
        <ErrorState error={detail.error} />
      ) : !d ? (
        <Spinner />
      ) : uploading ? (
        <form
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            const parsed = parseJsonl(jsonl)
            setParseError(parsed.error)
            if (!parsed.error) upload.mutate(parsed.cases)
          }}
        >
          <p className="text-sm text-ink-2">
            One case per line (JSON Lines). <code>input</code> takes <code>messages</code>, a <code>prompt</code> string, or
            <code> variables</code> for a prompt-template target; <code>reference</code> is the expected answer used by scoring metrics.
          </p>
          <Textarea aria-label="Cases (JSONL)" rows={12} spellCheck={false} value={jsonl} onChange={(e) => setJsonl(e.target.value)} />
          <Field label="Version notes (optional)">{(fid) => <Input id={fid} value={notes} onChange={(e) => setNotes(e.target.value)} />}</Field>
          {parseError && <p role="alert" className="text-sm text-critical-ink">{parseError}</p>}
          <FormError error={upload.error} />
          <div className="flex justify-end gap-2">
            <Button onClick={() => setUploading(false)}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={upload.isPending}>Create version</Button>
          </div>
        </form>
      ) : (
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center gap-2">
            <Select aria-label="Version" className="w-56" value={shown ?? ''} onChange={(e) => setVersion(Number(e.target.value))} disabled={versions.length === 0}>
              {versions.length === 0 && <option value="">No versions yet</option>}
              {versions.map((v) => (
                <option key={v.id} value={v.version}>v{v.version} · {v.case_count} cases · {dt(v.created_at)}</option>
              ))}
            </Select>
            {canEdit && <Button variant="primary" size="sm" onClick={() => setUploading(true)}>Upload new version</Button>}
          </div>
          {shown !== null && <Cases orgId={orgId} projectId={projectId} datasetId={d.id} version={shown} notes={versions.find((v) => v.version === shown)?.notes ?? null} />}
        </div>
      )}
    </Modal>
  )
}

function Cases({ orgId, projectId, datasetId, version, notes }: { orgId: string; projectId: string; datasetId: string; version: number; notes: string | null }) {
  const cases = useInfiniteQuery({
    queryKey: ['cases', orgId, datasetId, version],
    queryFn: ({ pageParam }) =>
      api.get<Page<EvalCase>>(projectPath(orgId, projectId, `/datasets/${datasetId}/versions/${version}/cases`), { limit: 50, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (p) => p.next_cursor ?? undefined,
  })
  const rows = cases.data?.pages.flatMap((p) => p.data) ?? []
  const preview = (v: unknown) => {
    const s = typeof v === 'string' ? v : JSON.stringify(v)
    return s && s.length > 160 ? `${s.slice(0, 160)}…` : (s ?? DASH)
  }
  return (
    <div>
      {notes && <p className="mb-2 text-sm text-ink-2">{notes}</p>}
      {cases.isError ? (
        <ErrorState error={cases.error} />
      ) : cases.isPending ? (
        <Spinner />
      ) : (
        <>
          <DataTable
            dense
            rows={rows}
            rowKey={(c) => c.id}
            columns={[
              { key: 'o', header: '#', numeric: true, cell: (c) => num(c.ordinal) },
              { key: 'x', header: 'External ID', cell: (c) => c.external_id ?? DASH },
              { key: 'i', header: 'Input', cell: (c) => <code className="break-all text-xs">{preview(c.input)}</code> },
              { key: 'r', header: 'Reference', cell: (c) => <code className="break-all text-xs">{c.reference === null || c.reference === undefined ? DASH : preview(c.reference)}</code> },
            ]}
          />
          <LoadMore hasMore={cases.hasNextPage} loading={cases.isFetchingNextPage} onClick={() => void cases.fetchNextPage()} />
        </>
      )}
    </div>
  )
}

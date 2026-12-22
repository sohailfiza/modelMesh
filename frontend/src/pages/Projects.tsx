import { useState } from 'react'

import { DataTable } from '../components/DataTable'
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
  Spinner,
  StatusPill,
} from '../components/ui'
import { orgPath, useProjects } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { dt } from '../lib/format'
import { api } from '../services/api'
import type { Project } from '../types/api'

export function ProjectsPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const [showArchived, setShowArchived] = useState(false)
  const projects = useProjects(orgId, showArchived)
  const [editing, setEditing] = useState<Project | 'new' | null>(null)
  const [name, setName] = useState('')

  const save = useAction(
    () =>
      editing === 'new'
        ? api.post<Project>(orgPath(orgId, '/projects'), { name })
        : api.patch<Project>(orgPath(orgId, `/projects/${(editing as Project).id}`), { name }),
    [['projects', orgId]],
    () => setEditing(null),
  )
  const archive = useAction(
    (id: string) => api.post(orgPath(orgId, `/projects/${id}/archive`)),
    [['projects', orgId]],
  )

  return (
    <>
      <PageHeader
        title="Projects"
        description="Projects group API keys, prompts, datasets and experiments inside an organization. Archiving revokes nothing retroactively but blocks new traffic."
        actions={
          can('admin') && (
            <Button
              variant="primary"
              onClick={() => {
                setName('')
                setEditing('new')
              }}
            >
              New project
            </Button>
          )
        }
      />
      <div className="mb-3">
        <Checkbox label="Show archived projects" checked={showArchived} onChange={setShowArchived} />
      </div>
      <Card bodyClassName="p-2">
        {projects.isError ? (
          <ErrorState error={projects.error} />
        ) : projects.isPending ? (
          <Spinner />
        ) : (
          <DataTable
            rows={projects.data}
            rowKey={(p) => p.id}
            empty="No projects yet."
            columns={[
              { key: 'n', header: 'Name', cell: (p) => <span className="font-medium">{p.name}</span> },
              { key: 's', header: 'Slug', cell: (p) => <code className="text-xs">{p.slug}</code> },
              {
                key: 'st',
                header: 'Status',
                cell: (p) => (p.archived_at ? <StatusPill tone="neutral">archived {dt(p.archived_at)}</StatusPill> : <StatusPill tone="good">active</StatusPill>),
              },
              { key: 'id', header: 'ID', cell: (p) => <code className="text-xs text-ink-2">{p.id}</code> },
              { key: 'c', header: 'Created', cell: (p) => dt(p.created_at) },
              {
                key: 'a',
                header: '',
                cell: (p) =>
                  can('admin') && !p.archived_at ? (
                    <div className="flex justify-end gap-2">
                      <Button
                        size="sm"
                        onClick={() => {
                          setName(p.name)
                          setEditing(p)
                        }}
                      >
                        Rename
                      </Button>
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={() => {
                          if (confirm(`Archive ${p.name}? Its API keys stop working.`)) archive.mutate(p.id)
                        }}
                      >
                        Archive
                      </Button>
                    </div>
                  ) : null,
              },
            ]}
          />
        )}
        <FormError error={archive.error} />
      </Card>
      <Modal
        open={editing !== null}
        title={editing === 'new' ? 'New project' : 'Rename project'}
        onClose={() => setEditing(null)}
        footer={
          <>
            <Button onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" form="project-form" disabled={save.isPending}>
              Save
            </Button>
          </>
        }
      >
        <form
          id="project-form"
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            save.mutate(undefined)
          }}
        >
          <Field label="Name">
            {(id) => <Input id={id} required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <FormError error={save.error} />
        </form>
      </Modal>
    </>
  )
}

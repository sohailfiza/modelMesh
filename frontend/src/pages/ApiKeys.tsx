import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { ProjectPicker } from '../components/FilterBar'
import {
  Button,
  Card,
  Checkbox,
  EmptyState,
  ErrorState,
  Field,
  FormError,
  Input,
  Modal,
  Notice,
  PageHeader,
  Spinner,
  StatusPill,
  Tag,
} from '../components/ui'
import { projectPath } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg, useOrgId } from '../hooks/useOrg'
import { useCurrentProject } from '../hooks/useProject'
import { ago, dt } from '../lib/format'
import { api } from '../services/api'
import type { ApiKey, ApiKeyCreated, ApiKeyScope, Page } from '../types/api'

const SCOPES: { id: ApiKeyScope; label: string }[] = [
  { id: 'chat', label: 'chat — call /v1/chat/completions and /v1/feedback' },
  { id: 'models:read', label: 'models:read — list models' },
  { id: 'usage:read', label: 'usage:read — read /v1/usage' },
  { id: 'debug', label: 'debug — include routing details in responses' },
]

function keyState(k: ApiKey) {
  if (k.revoked_at) return <StatusPill tone="neutral">revoked</StatusPill>
  if (k.expires_at && new Date(k.expires_at) < new Date()) return <StatusPill tone="warning">expired</StatusPill>
  return <StatusPill tone="good">active</StatusPill>
}

export function ApiKeysPage() {
  const orgId = useOrgId()
  const { can } = useOrg()
  const { projectId, none } = useCurrentProject()
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<ApiKeyCreated | null>(null)
  const [name, setName] = useState('')
  const [scopes, setScopes] = useState<ApiKeyScope[]>(['chat', 'models:read', 'usage:read'])
  const [expires, setExpires] = useState('')

  const keys = useQuery({
    queryKey: ['api-keys', orgId, projectId],
    queryFn: () => api.get<Page<ApiKey>>(projectPath(orgId, projectId!, '/api-keys'), { limit: 200 }),
    enabled: Boolean(projectId),
  })
  const create = useAction(
    () =>
      api.post<ApiKeyCreated>(projectPath(orgId, projectId!, '/api-keys'), {
        name,
        scopes,
        expires_at: expires ? new Date(`${expires}T23:59:59Z`).toISOString() : null,
      }),
    [['api-keys', orgId, projectId]],
    (key) => {
      setCreating(false)
      setCreated(key)
      setName('')
    },
  )
  const revoke = useAction(
    (id: string) => api.post(projectPath(orgId, projectId!, `/api-keys/${id}/revoke`)),
    [['api-keys', orgId, projectId]],
  )

  return (
    <>
      <PageHeader
        title="API keys"
        description="Keys authenticate client applications to the gateway. Only a hash is stored; the full key is shown once, at creation."
        actions={
          <>
            <ProjectPicker />
            {can('admin') && projectId && (
              <Button variant="primary" onClick={() => setCreating(true)}>
                New key
              </Button>
            )}
          </>
        }
      />
      {none ? (
        <EmptyState title="No projects yet">Create a project first.</EmptyState>
      ) : (
        <Card bodyClassName="p-2">
          {keys.isError ? (
            <ErrorState error={keys.error} />
          ) : !keys.data ? (
            <Spinner />
          ) : (
            <DataTable
              rows={keys.data.data}
              rowKey={(k) => k.id}
              empty="No keys in this project."
              columns={[
                { key: 'n', header: 'Name', cell: (k) => <span className="font-medium">{k.name}</span> },
                { key: 'p', header: 'Key', cell: (k) => <code className="text-xs">mm_live_{k.prefix}_…</code> },
                { key: 's', header: 'Scopes', cell: (k) => <div className="flex flex-wrap gap-1">{k.scopes.map((s) => <Tag key={s}>{s}</Tag>)}</div> },
                { key: 'st', header: 'Status', cell: keyState },
                { key: 'u', header: 'Last used', cell: (k) => ago(k.last_used_at) },
                { key: 'e', header: 'Expires', cell: (k) => (k.expires_at ? dt(k.expires_at) : 'never') },
                { key: 'c', header: 'Created', cell: (k) => dt(k.created_at) },
                {
                  key: 'a',
                  header: '',
                  cell: (k) =>
                    can('admin') && !k.revoked_at ? (
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={() => {
                          if (confirm(`Revoke ${k.name}? Clients using it fail immediately.`)) revoke.mutate(k.id)
                        }}
                      >
                        Revoke
                      </Button>
                    ) : null,
                },
              ]}
            />
          )}
          <FormError error={revoke.error} />
        </Card>
      )}
      <Modal
        open={creating}
        title="New API key"
        onClose={() => setCreating(false)}
        footer={
          <>
            <Button onClick={() => setCreating(false)}>Cancel</Button>
            <Button variant="primary" type="submit" form="key-form" disabled={create.isPending || scopes.length === 0}>
              Create key
            </Button>
          </>
        }
      >
        <form
          id="key-form"
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            create.mutate(undefined)
          }}
        >
          <Field label="Name">
            {(id) => <Input id={id} required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <fieldset className="flex flex-col gap-1.5">
            <legend className="mb-1 text-xs font-medium text-ink-2">Scopes</legend>
            {SCOPES.map((s) => (
              <Checkbox
                key={s.id}
                label={s.label}
                checked={scopes.includes(s.id)}
                onChange={(on) => setScopes(on ? [...scopes, s.id] : scopes.filter((x) => x !== s.id))}
              />
            ))}
          </fieldset>
          <Field label="Expires (optional, end of day UTC)">
            {(id) => <Input id={id} type="date" value={expires} onChange={(e) => setExpires(e.target.value)} />}
          </Field>
          <FormError error={create.error} />
        </form>
      </Modal>
      <Modal
        open={created !== null}
        title="Copy your new key"
        onClose={() => setCreated(null)}
        footer={<Button variant="primary" onClick={() => setCreated(null)}>Done</Button>}
      >
        {created && (
          <div className="flex flex-col gap-3">
            <Notice tone="warning">This is the only time the full key is shown. Store it in a secret manager now.</Notice>
            <code className="block break-all rounded-md bg-surface-2 p-3 font-mono text-xs" data-testid="new-key">
              {created.key}
            </code>
            <Button size="sm" onClick={() => void navigator.clipboard?.writeText(created.key)}>
              Copy to clipboard
            </Button>
          </div>
        )}
      </Modal>
    </>
  )
}

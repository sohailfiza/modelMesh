import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import type { FormEvent } from 'react'

import { DataTable } from '../components/DataTable'
import {
  Button,
  Card,
  ErrorState,
  Field,
  FormError,
  Input,
  Modal,
  PageHeader,
  Select,
  Spinner,
  Tag,
} from '../components/ui'
import { orgPath } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg } from '../hooks/useOrg'
import { dt } from '../lib/format'
import { api } from '../services/api'
import { useMe } from '../services/auth'
import type { Member, Organization, Role } from '../types/api'

const ROLES: Role[] = ['viewer', 'developer', 'admin', 'owner']

export function OrganizationsPage() {
  const { orgs, org, select, can } = useOrg()
  const [creating, setCreating] = useState(false)
  const [name, setName] = useState('')
  const create = useAction(
    (n: string) => api.post<Organization>('/admin/v1/orgs', { name: n }),
    [['orgs']],
    (created) => {
      select(created.id)
      setCreating(false)
      setName('')
    },
  )

  return (
    <>
      <PageHeader
        title="Organizations"
        description="An organization is the tenant boundary: projects, keys, usage, prompts and evaluation data never cross it."
        actions={
          <Button variant="primary" onClick={() => setCreating(true)}>
            New organization
          </Button>
        }
      />
      <Card bodyClassName="p-2">
        <DataTable
          rows={orgs}
          rowKey={(o) => o.id}
          onRowClick={(o) => select(o.id)}
          empty="You do not belong to any organization yet."
          columns={[
            {
              key: 'n',
              header: 'Name',
              cell: (o) => (
                <span className="font-medium">
                  {o.name} {o.id === org?.id && <Tag>selected</Tag>}
                </span>
              ),
            },
            { key: 's', header: 'Slug', cell: (o) => <code className="text-xs">{o.slug}</code> },
            { key: 'r', header: 'Your role', cell: (o) => o.role ?? 'platform admin' },
            { key: 'c', header: 'Created', cell: (o) => dt(o.created_at) },
          ]}
        />
      </Card>
      {org && (
        <div className="mt-4">
          <Members orgId={org.id} canManage={can('admin')} canOwn={can('owner')} />
        </div>
      )}
      <Modal
        open={creating}
        title="New organization"
        onClose={() => setCreating(false)}
        footer={
          <>
            <Button onClick={() => setCreating(false)}>Cancel</Button>
            <Button variant="primary" type="submit" form="org-form" disabled={create.isPending}>
              Create
            </Button>
          </>
        }
      >
        <form
          id="org-form"
          className="flex flex-col gap-3"
          onSubmit={(e: FormEvent) => {
            e.preventDefault()
            create.mutate(name)
          }}
        >
          <Field label="Name">
            {(id) => <Input id={id} required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <FormError error={create.error} />
        </form>
      </Modal>
    </>
  )
}

function Members({ orgId, canManage, canOwn }: { orgId: string; canManage: boolean; canOwn: boolean }) {
  const me = useMe()
  const members = useQuery({
    queryKey: ['members', orgId],
    queryFn: () => api.get<Member[]>(orgPath(orgId, '/members')),
  })
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<Role>('developer')
  const add = useAction(
    () => api.post(orgPath(orgId, '/members'), { email, role }),
    [['members', orgId]],
    () => setEmail(''),
  )
  const update = useAction(
    (v: { userId: string; role: Role }) => api.patch(orgPath(orgId, `/members/${v.userId}`), { role: v.role }),
    [['members', orgId]],
  )
  const remove = useAction(
    (userId: string) => api.del(orgPath(orgId, `/members/${userId}`)),
    [['members', orgId]],
  )
  const assignable = ROLES.filter((r) => r !== 'owner' || canOwn)

  return (
    <Card title="Members" subtitle="Roles: viewer (read), developer (+ prompts, datasets, runs, experiments), admin (+ keys, limits, budgets, members), owner (+ delete)">
      {members.isError ? (
        <ErrorState error={members.error} />
      ) : members.isPending ? (
        <Spinner />
      ) : (
        <DataTable
          rows={members.data}
          rowKey={(m) => m.user_id}
          columns={[
            { key: 'e', header: 'Email', cell: (m) => m.email },
            {
              key: 'r',
              header: 'Role',
              cell: (m) =>
                canManage && m.user_id !== me.user.id && (m.role !== 'owner' || canOwn) ? (
                  <Select
                    aria-label={`Role for ${m.email}`}
                    className="w-36"
                    value={m.role}
                    onChange={(e) => update.mutate({ userId: m.user_id, role: e.target.value as Role })}
                  >
                    {assignable.map((r) => (
                      <option key={r} value={r}>
                        {r}
                      </option>
                    ))}
                  </Select>
                ) : (
                  m.role
                ),
            },
            { key: 'j', header: 'Joined', cell: (m) => dt(m.joined_at) },
            {
              key: 'x',
              header: '',
              cell: (m) =>
                canManage && m.user_id !== me.user.id && (m.role !== 'owner' || canOwn) ? (
                  <Button
                    size="sm"
                    variant="danger"
                    onClick={() => {
                      if (confirm(`Remove ${m.email} from this organization?`)) remove.mutate(m.user_id)
                    }}
                  >
                    Remove
                  </Button>
                ) : null,
            },
          ]}
        />
      )}
      <FormError error={update.error ?? remove.error} />
      {canManage && (
        <form
          className="mt-4 flex flex-wrap items-end gap-2 border-t border-line pt-4"
          onSubmit={(e) => {
            e.preventDefault()
            add.mutate(undefined)
          }}
        >
          <Field label="Add an existing user by email" className="w-72">
            {(id) => <Input id={id} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} />}
          </Field>
          <Field label="Role" className="w-36">
            {(id) => (
              <Select id={id} value={role} onChange={(e) => setRole(e.target.value as Role)}>
                {assignable.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Button type="submit" disabled={add.isPending}>
            Add member
          </Button>
          <div className="basis-full">
            <FormError error={add.error} />
          </div>
        </form>
      )}
    </Card>
  )
}

import { useInfiniteQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable, LoadMore } from '../components/DataTable'
import {
  Button,
  Card,
  ErrorState,
  Field,
  FormError,
  Input,
  KeyValue,
  Notice,
  PageHeader,
  Spinner,
  Tag,
} from '../components/ui'
import { orgPath } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg } from '../hooks/useOrg'
import { DASH, dt, shortId } from '../lib/format'
import { api } from '../services/api'
import { useMe } from '../services/auth'
import type { AuditEntry, Page } from '../types/api'

export function SettingsPage() {
  const me = useMe()
  const { org, can } = useOrg()
  return (
    <>
      <PageHeader title="Settings" description="Your account, the selected organization and its audit trail." />
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Account">
          <KeyValue
            items={[
              ['Email', me.user.email],
              ['Display name', me.user.display_name ?? DASH],
              ['Platform administrator', me.user.is_platform_admin ? 'yes' : 'no'],
              ['Memberships', me.memberships.map((m) => `${m.organization_name} (${m.role})`).join(', ') || DASH],
              ['Created', dt(me.user.created_at)],
            ]}
          />
        </Card>
        <ChangePassword />
        {org && (
          <Card title="Organization">
            <KeyValue
              items={[
                ['Name', org.name],
                ['Slug', <code key="slug" className="text-xs">{org.slug}</code>],
                ['ID', <code key="id" className="text-xs">{org.id}</code>],
                ['Settings', <code key="settings" className="break-all text-xs">{JSON.stringify(org.settings)}</code>],
              ]}
            />
            <p className="mt-3 text-xs text-ink-2">
              Organization settings (cache policy, prompt and response logging, Redis-outage behaviour) are managed through the admin API;
              see docs/API_DESIGN.md.
            </p>
          </Card>
        )}
      </div>
      {org && can('admin') && (
        <div className="mt-4">
          <AuditLog orgId={org.id} />
        </div>
      )}
    </>
  )
}

function ChangePassword() {
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [done, setDone] = useState(false)
  const change = useAction(
    () => api.post('/admin/v1/auth/change-password', { current_password: current, new_password: next }),
    [],
    () => {
      setDone(true)
      setCurrent('')
      setNext('')
    },
  )
  return (
    <Card title="Change password" subtitle="Other sessions are signed out.">
      <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); setDone(false); change.mutate(undefined) }}>
        <Field label="Current password">{(id) => <Input id={id} type="password" autoComplete="current-password" required value={current} onChange={(e) => setCurrent(e.target.value)} />}</Field>
        <Field label="New password" hint="At least 12 characters.">
          {(id) => <Input id={id} type="password" autoComplete="new-password" required minLength={12} value={next} onChange={(e) => setNext(e.target.value)} />}
        </Field>
        <FormError error={change.error} />
        {done && <Notice tone="good">Password changed.</Notice>}
        <div><Button type="submit" disabled={change.isPending}>Change password</Button></div>
      </form>
    </Card>
  )
}

function AuditLog({ orgId }: { orgId: string }) {
  const [action, setAction] = useState('')
  const [applied, setApplied] = useState('')
  const log = useInfiniteQuery({
    queryKey: ['audit', orgId, applied],
    queryFn: ({ pageParam }) => api.get<Page<AuditEntry>>(orgPath(orgId, '/audit-logs'), { action: applied || undefined, limit: 50, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (p) => p.next_cursor ?? undefined,
  })
  const rows = log.data?.pages.flatMap((p) => p.data) ?? []
  return (
    <Card
      title="Audit log"
      subtitle="Administrative changes in this organization, newest first. Secrets are redacted when entries are written."
      actions={
        <form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); setApplied(action) }}>
          <Input aria-label="Action prefix" placeholder="action prefix, e.g. api_key." className="w-56" value={action} onChange={(e) => setAction(e.target.value)} />
          <Button size="sm" type="submit">Filter</Button>
        </form>
      }
    >
      {log.isError ? (
        <ErrorState error={log.error} />
      ) : log.isPending ? (
        <Spinner />
      ) : (
        <>
          <DataTable
            dense
            rows={rows}
            rowKey={(r) => r.id}
            empty="No audit entries."
            columns={[
              { key: 't', header: 'Time', cell: (r) => <span className="whitespace-nowrap">{dt(r.created_at)}</span> },
              { key: 'a', header: 'Action', cell: (r) => <Tag>{r.action}</Tag> },
              { key: 'w', header: 'Actor', cell: (r) => r.actor_email ?? (r.actor_type === 'system' ? 'system' : `${r.actor_type} …${shortId(r.actor_id)}`) },
              { key: 'tg', header: 'Target', cell: (r) => (r.target_type ? `${r.target_type} …${shortId(r.target_id)}` : DASH) },
              { key: 'c', header: 'Changes', cell: (r) => (r.changes ? <code className="line-clamp-2 break-all text-xs">{JSON.stringify(r.changes)}</code> : DASH) },
            ]}
          />
          <LoadMore hasMore={log.hasNextPage} loading={log.isFetchingNextPage} onClick={() => void log.fetchNextPage()} />
        </>
      )}
    </Card>
  )
}

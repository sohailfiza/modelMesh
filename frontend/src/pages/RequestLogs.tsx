import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable, LoadMore } from '../components/DataTable'
import { FilterBar } from '../components/FilterBar'
import {
  Card,
  ErrorState,
  JsonBlock,
  KeyValue,
  Modal,
  PageHeader,
  Select,
  Spinner,
  StatusPill,
  Tag,
} from '../components/ui'
import type { Tone } from '../components/ui'
import { orgPath, useModels } from '../hooks/queries'
import { analyticsQuery, useFilters } from '../hooks/useFilters'
import { useOrgId } from '../hooks/useOrg'
import { DASH, dt, ms, num, shortId, usd } from '../lib/format'
import { api } from '../services/api'
import type { Page, RequestDetail, RequestSummary } from '../types/api'

const STATUS_TONE: Record<string, Tone> = { success: 'good', error: 'critical', cancelled: 'neutral' }

export function RequestStatus({ status, code }: { status: string; code?: number | null }) {
  return (
    <StatusPill tone={STATUS_TONE[status] ?? 'neutral'}>
      {status}
      {code ? ` · ${code}` : ''}
    </StatusPill>
  )
}

export function RequestLogsPage() {
  const orgId = useOrgId()
  const { filters } = useFilters()
  const [status, setStatus] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const models = useModels()
  const modelRef = new Map((models.data ?? []).map((m) => [m.id, m.ref]))

  const list = useInfiniteQuery({
    queryKey: ['requests', orgId, filters, status],
    queryFn: ({ pageParam }) =>
      api.get<Page<RequestSummary>>(orgPath(orgId, '/requests'), {
        ...analyticsQuery(filters),
        status: status || undefined,
        limit: 50,
        cursor: pageParam,
      }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  })
  const rows = list.data?.pages.flatMap((p) => p.data) ?? []

  return (
    <>
      <PageHeader
        title="Request logs"
        description="One row per gateway call, newest first. Prompt and response bodies are not stored in the request log."
        actions={
          <Select aria-label="Status" value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">Any status</option>
            <option value="success">Success</option>
            <option value="error">Error</option>
            <option value="cancelled">Cancelled</option>
          </Select>
        }
      />
      <FilterBar />
      <Card bodyClassName="p-0">
        {list.isError ? (
          <div className="p-4">
            <ErrorState error={list.error} retry={() => void list.refetch()} />
          </div>
        ) : list.isPending ? (
          <div className="p-4">
            <Spinner />
          </div>
        ) : (
          <div className="p-2">
            <DataTable
              rows={rows}
              rowKey={(r) => r.id}
              onRowClick={(r) => setSelected(r.id)}
              empty="No requests match these filters."
              columns={[
                { key: 't', header: 'Time', cell: (r) => <span className="whitespace-nowrap">{dt(r.created_at)}</span> },
                { key: 's', header: 'Status', cell: (r) => <RequestStatus status={r.status} code={r.http_status} /> },
                {
                  key: 'm',
                  header: 'Model',
                  cell: (r) => (
                    <div>
                      <div>{r.final_model_id ? (modelRef.get(r.final_model_id) ?? shortId(r.final_model_id)) : DASH}</div>
                      {r.requested_model && r.final_model_id && modelRef.get(r.final_model_id) !== r.requested_model && (
                        <div className="text-xs text-ink-3">requested {r.requested_model}</div>
                      )}
                    </div>
                  ),
                },
                {
                  key: 'f',
                  header: 'Flags',
                  cell: (r) => (
                    <div className="flex flex-wrap gap-1">
                      {r.stream && <Tag>stream</Tag>}
                      {r.fallback_used && <Tag>fallback</Tag>}
                      {r.cache_result && r.cache_result !== 'miss' && r.cache_result !== 'off' && <Tag>cache {r.cache_result}</Tag>}
                      {r.attempt_count > 1 && <Tag>{r.attempt_count} attempts</Tag>}
                      {r.error_code && <Tag>{r.error_code}</Tag>}
                    </div>
                  ),
                },
                { key: 'l', header: 'Latency', numeric: true, cell: (r) => ms(r.latency_ms) },
                {
                  key: 'tok',
                  header: 'Tokens in / out',
                  numeric: true,
                  cell: (r) => `${num(r.input_tokens)} / ${num(r.output_tokens)}${r.usage_source === 'estimated' ? ' *' : ''}`,
                },
                { key: 'c', header: 'Cost', numeric: true, cell: (r) => usd(r.cost_usd) },
              ]}
            />
            <LoadMore hasMore={list.hasNextPage} loading={list.isFetchingNextPage} onClick={() => void list.fetchNextPage()} />
            {rows.some((r) => r.usage_source === 'estimated') && (
              <p className="px-3 pb-2 pt-1 text-xs text-ink-3">* Estimated token counts (the provider reported none).</p>
            )}
          </div>
        )}
      </Card>
      <RequestDetailModal orgId={orgId} id={selected} onClose={() => setSelected(null)} modelRef={modelRef} />
    </>
  )
}

function RequestDetailModal({
  orgId,
  id,
  onClose,
  modelRef,
}: {
  orgId: string
  id: string | null
  onClose: () => void
  modelRef: Map<string, string>
}) {
  const detail = useQuery({
    queryKey: ['request', orgId, id],
    queryFn: () => api.get<RequestDetail>(orgPath(orgId, `/requests/${id}`)),
    enabled: Boolean(id),
  })
  const d = detail.data
  return (
    <Modal open={Boolean(id)} title="Request detail" onClose={onClose} wide>
      {detail.isError ? (
        <ErrorState error={detail.error} />
      ) : !d ? (
        <Spinner />
      ) : (
        <div className="flex flex-col gap-5">
          <KeyValue
            items={[
              ['Request ID', <code key="id" className="font-mono text-xs">{d.id}</code>],
              ['Time', dt(d.created_at)],
              ['Status', <RequestStatus key="status" status={d.status} code={d.http_status} />],
              ['Error', d.error_code ? `${d.error_type ?? ''} ${d.error_code}` : DASH],
              ['Requested model', d.requested_model ?? DASH],
              ['Final model', d.final_model_id ? (modelRef.get(d.final_model_id) ?? d.final_model_id) : DASH],
              ['Latency / overhead', `${ms(d.latency_ms)} / ${ms(d.gateway_overhead_ms)}`],
              ['Time to first token', ms(d.ttft_ms)],
              ['Tokens in / out / cached', `${num(d.input_tokens)} / ${num(d.output_tokens)} / ${num(d.cached_input_tokens)}`],
              ['Usage source', d.usage_source ?? DASH],
              ['Cost', usd(d.cost_usd, { precise: true })],
              ['Cache', d.cache_result ?? DASH],
              ['End user', d.end_user ?? DASH],
              ['Client request ID', d.client_request_id ?? DASH],
            ]}
          />
          <div>
            <h3 className="mb-2 text-sm font-semibold">Provider attempts</h3>
            <DataTable
              dense
              rows={d.attempts}
              rowKey={(a) => String(a.attempt_no)}
              empty="No provider was called (served from cache or rejected before routing)."
              columns={[
                { key: 'n', header: '#', cell: (a) => a.attempt_no },
                { key: 'p', header: 'Provider / model', cell: (a) => (a.model_id ? (modelRef.get(a.model_id) ?? a.provider) : a.provider) },
                { key: 'o', header: 'Outcome', cell: (a) => <StatusPill tone={a.outcome === 'success' ? 'good' : a.outcome === 'error' ? 'critical' : 'neutral'}>{a.outcome}</StatusPill> },
                { key: 'e', header: 'Error', cell: (a) => (a.error_kind ? `${a.error_kind}${a.http_status ? ` (${a.http_status})` : ''}` : DASH) },
                { key: 'l', header: 'Latency', numeric: true, cell: (a) => ms(a.latency_ms) },
                { key: 'r', header: 'Backoff', numeric: true, cell: (a) => ms(a.retry_delay_ms) },
                { key: 'b', header: 'Possibly billed', cell: (a) => (a.possibly_billed ? 'yes' : 'no') },
              ]}
            />
          </div>
          <div>
            <h3 className="mb-2 text-sm font-semibold">Usage records</h3>
            <DataTable
              dense
              rows={d.usage}
              rowKey={(u) => u.id}
              empty="No usage recorded."
              columns={[
                { key: 'p', header: 'Provider', cell: (u) => u.provider },
                { key: 'i', header: 'Input', numeric: true, cell: (u) => num(u.input_tokens) },
                { key: 'o', header: 'Output', numeric: true, cell: (u) => num(u.output_tokens) },
                { key: 's', header: 'Source', cell: (u) => u.usage_source },
                { key: 'c', header: 'Cost', numeric: true, cell: (u) => usd(u.cost_usd, { precise: true }) },
              ]}
            />
          </div>
          {d.routing_decision && (
            <div>
              <h3 className="mb-2 text-sm font-semibold">Routing decision</h3>
              <JsonBlock value={d.routing_decision} />
            </div>
          )}
          <div>
            <h3 className="mb-2 text-sm font-semibold">Prompt and response</h3>
            {d.payload ? (
              <div className="space-y-2">
                <p className="text-xs text-ink-2">
                  Secret-looking values are redacted and long text is truncated. Deleted after {dt(d.payload.expires_at)}.
                </p>
                <JsonBlock value={d.payload.request} />
                {d.payload.response && <JsonBlock value={d.payload.response} />}
              </div>
            ) : (
              <p className="text-sm text-ink-2">
                {d.payload_stored
                  ? 'Stored, but reading payloads requires the developer role.'
                  : 'Not stored. Payload logging is off for this project (settings.payload_logging).'}
              </p>
            )}
          </div>
        </div>
      )}
    </Modal>
  )
}

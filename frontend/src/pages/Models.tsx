import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { DataTable } from '../components/DataTable'
import { JsonEditor } from '../components/JsonEditor'
import {
  Card,
  ErrorState,
  FormError,
  Modal,
  PageHeader,
  Select,
  Spinner,
  StatusPill,
  Tag,
} from '../components/ui'
import type { Tone } from '../components/ui'
import { useModels } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg } from '../hooks/useOrg'
import { DASH, count, dt, usd } from '../lib/format'
import { api } from '../services/api'
import type { Model, Pricing } from '../types/api'

const STATUS_TONE: Record<string, Tone> = { active: 'good', deprecated: 'warning', disabled: 'neutral' }

export function ModelsPage() {
  const { isPlatformAdmin } = useOrg()
  const models = useModels()
  const [selected, setSelected] = useState<Model | null>(null)
  const [provider, setProvider] = useState('')
  const rows = (models.data ?? []).filter((m) => !provider || m.provider === provider)
  const providers = [...new Set((models.data ?? []).map((m) => m.provider))].sort()

  return (
    <>
      <PageHeader
        title="Model registry"
        description="Every routable model with its limits, capabilities and the price in force now. Prices are versioned; each request records the version it was charged at."
        actions={
          <Select aria-label="Provider" value={provider} onChange={(e) => setProvider(e.target.value)}>
            <option value="">All providers</option>
            {providers.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </Select>
        }
      />
      <Card bodyClassName="p-2">
        {models.isError ? (
          <ErrorState error={models.error} />
        ) : models.isPending ? (
          <Spinner />
        ) : (
          <DataTable
            rows={rows}
            rowKey={(m) => m.id}
            onRowClick={setSelected}
            columns={[
              { key: 'r', header: 'Model', cell: (m) => <span className="font-medium">{m.ref}</span> },
              { key: 's', header: 'Status', cell: (m) => <StatusPill tone={STATUS_TONE[m.status] ?? 'neutral'}>{m.status}</StatusPill> },
              { key: 'cap', header: 'Capabilities', cell: (m) => <div className="flex flex-wrap gap-1">{m.capabilities.map((c) => <Tag key={c}>{c}</Tag>)}</div> },
              { key: 'cw', header: 'Context', numeric: true, cell: (m) => count(m.context_window) },
              { key: 'mo', header: 'Max output', numeric: true, cell: (m) => count(m.max_output_tokens) },
              { key: 'pi', header: 'Input / 1M', numeric: true, cell: (m) => (m.pricing ? usd(m.pricing.input_per_mtok, { precise: true }) : DASH) },
              { key: 'po', header: 'Output / 1M', numeric: true, cell: (m) => (m.pricing ? usd(m.pricing.output_per_mtok, { precise: true }) : DASH) },
              { key: 'pv', header: 'Price version', numeric: true, cell: (m) => (m.pricing ? `v${m.pricing.version}` : 'none') },
            ]}
          />
        )}
      </Card>
      <ModelModal model={selected} onClose={() => setSelected(null)} canEdit={isPlatformAdmin} />
    </>
  )
}

function ModelModal({ model, onClose, canEdit }: { model: Model | null; onClose: () => void; canEdit: boolean }) {
  const history = useQuery({
    queryKey: ['pricing', model?.id],
    queryFn: () => api.get<Pricing[]>(`/admin/v1/models/${model!.id}/pricing`),
    enabled: Boolean(model),
  })
  const setStatus = useAction(
    (status: string) => api.patch<Model>(`/admin/v1/models/${model!.id}`, { status }),
    [['models']],
  )
  const addPrice = useAction(
    (body: unknown) => api.post<Pricing>(`/admin/v1/models/${model!.id}/pricing`, body),
    [['models'], ['pricing', model?.id]],
  )
  if (!model) return null
  return (
    <Modal open title={model.ref} onClose={onClose} wide>
      <div className="flex flex-col gap-5">
        {canEdit && (
          <div className="flex items-center gap-2">
            <span className="text-sm text-ink-2">Status</span>
            <Select
              aria-label="Model status"
              className="w-40"
              value={model.status}
              onChange={(e) => setStatus.mutate(e.target.value)}
            >
              <option value="active">active</option>
              <option value="deprecated">deprecated</option>
              <option value="disabled">disabled</option>
            </Select>
            <FormError error={setStatus.error} />
          </div>
        )}
        <div>
          <h3 className="mb-2 text-sm font-semibold">Pricing history</h3>
          {history.isError ? (
            <ErrorState error={history.error} />
          ) : (
            <DataTable
              dense
              rows={history.data ?? []}
              rowKey={(p) => p.id}
              empty="No prices recorded; cost is unknown for this model."
              columns={[
                { key: 'v', header: 'Version', cell: (p) => `v${p.version}` },
                { key: 'i', header: 'Input / 1M', numeric: true, cell: (p) => usd(p.input_per_mtok, { precise: true }) },
                { key: 'o', header: 'Output / 1M', numeric: true, cell: (p) => usd(p.output_per_mtok, { precise: true }) },
                { key: 'c', header: 'Cached input / 1M', numeric: true, cell: (p) => usd(p.cached_input_per_mtok, { precise: true }) },
                { key: 'f', header: 'Effective', cell: (p) => `${dt(p.effective_from)} → ${p.effective_to ? dt(p.effective_to) : 'now'}` },
                {
                  key: 's',
                  header: 'Source',
                  cell: (p) =>
                    p.source_url ? (
                      <a className="text-accent underline" href={p.source_url} target="_blank" rel="noreferrer noopener">
                        {p.as_of ?? 'link'}
                      </a>
                    ) : (
                      (p.notes ?? DASH)
                    ),
                },
              ]}
            />
          )}
        </div>
        {canEdit && (
          <div>
            <h3 className="mb-2 text-sm font-semibold">Add a price version</h3>
            <p className="mb-2 text-xs text-ink-2">
              A new version closes the current one at its effective time. Use Pricing → recalculate (API) to re-price
              past requests if a price was wrong.
            </p>
            <JsonEditor
              rows={8}
              initial={{
                input_per_mtok: model.pricing?.input_per_mtok ?? '0',
                output_per_mtok: model.pricing?.output_per_mtok ?? '0',
                cached_input_per_mtok: model.pricing?.cached_input_per_mtok ?? null,
                source_url: null,
                notes: null,
              }}
              submitLabel="Add price"
              busy={addPrice.isPending}
              error={addPrice.error}
              onSubmit={(v) => addPrice.mutate(v)}
            />
          </div>
        )}
      </div>
    </Modal>
  )
}

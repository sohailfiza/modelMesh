import { DataTable } from '../components/DataTable'
import { Button, Card, ErrorState, FormError, PageHeader, Spinner, StatusPill } from '../components/ui'
import { useModels, useProviders } from '../hooks/queries'
import { useAction } from '../hooks/mutations'
import { useOrg } from '../hooks/useOrg'
import { api } from '../services/api'

export function ProvidersPage() {
  const { isPlatformAdmin } = useOrg()
  const providers = useProviders()
  const models = useModels()
  const toggle = useAction(
    (v: { id: string; enabled: boolean }) => api.patch(`/admin/v1/providers/${v.id}`, { enabled: v.enabled }),
    [['providers'], ['models']],
  )
  const modelCount = (slug: string) => (models.data ?? []).filter((m) => m.provider === slug).length

  return (
    <>
      <PageHeader
        title="Provider configuration"
        description="Credentials are read from the deployment environment and never leave the server; this page only shows whether they are present. Disabling a provider removes its models from routing."
      />
      <Card bodyClassName="p-2">
        {providers.isError ? (
          <ErrorState error={providers.error} />
        ) : providers.isPending ? (
          <Spinner />
        ) : (
          <DataTable
            rows={providers.data}
            rowKey={(p) => p.id}
            columns={[
              { key: 'n', header: 'Provider', cell: (p) => <span className="font-medium">{p.display_name}</span> },
              { key: 's', header: 'Slug', cell: (p) => <code className="text-xs">{p.slug}</code> },
              {
                key: 'c',
                header: 'Credentials',
                cell: (p) =>
                  p.configured ? (
                    <StatusPill tone="good">configured</StatusPill>
                  ) : (
                    <StatusPill tone="neutral">not configured</StatusPill>
                  ),
              },
              {
                key: 'e',
                header: 'Routing',
                cell: (p) => (p.enabled ? <StatusPill tone="good">enabled</StatusPill> : <StatusPill tone="neutral">disabled</StatusPill>),
              },
              { key: 'm', header: 'Models', numeric: true, cell: (p) => modelCount(p.slug) },
              {
                key: 'a',
                header: '',
                cell: (p) =>
                  isPlatformAdmin ? (
                    <Button size="sm" onClick={() => toggle.mutate({ id: p.id, enabled: !p.enabled })}>
                      {p.enabled ? 'Disable' : 'Enable'}
                    </Button>
                  ) : null,
              },
            ]}
          />
        )}
        <FormError error={toggle.error} />
      </Card>
      {!isPlatformAdmin && <p className="mt-3 text-xs text-ink-3">Only platform administrators can change providers.</p>}
    </>
  )
}

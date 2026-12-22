import { RANGES, useFilters } from '../hooks/useFilters'
import type { RangeId } from '../hooks/useFilters'
import { useModels, useProjects, useProviders } from '../hooks/queries'
import { useOrg } from '../hooks/useOrg'
import { Input, Select } from './ui'

/**
 * One row of filters above everything it scopes: date range first, then tenant dimensions.
 * The organization (tenant) is chosen in the sidebar; these narrow within it.
 */
export function FilterBar({
  show = ['range', 'project', 'provider', 'model'],
}: {
  show?: ('range' | 'project' | 'provider' | 'model')[]
}) {
  const { filters, update } = useFilters()
  const { orgId } = useOrg()
  const projects = useProjects(orgId)
  const providers = useProviders()
  const models = useModels()
  const visibleModels = (models.data ?? []).filter(
    (m) => !filters.provider || m.provider === filters.provider,
  )

  return (
    <div className="mb-5 flex flex-wrap items-end gap-2" role="group" aria-label="Filters">
      {show.includes('range') && (
        <>
          <label className="sr-only" htmlFor="f-range">
            Date range
          </label>
          <Select
            id="f-range"
            className="w-40"
            value={filters.range}
            onChange={(e) => {
              const range = e.target.value as RangeId
              if (range === 'custom') {
                const end = new Date().toISOString().slice(0, 10)
                const start = new Date(Date.now() - 6 * 86_400_000).toISOString().slice(0, 10)
                update({ range, start: filters.start ?? start, end: filters.end ?? end })
              } else update({ range, start: null, end: null })
            }}
          >
            {RANGES.map((r) => (
              <option key={r.id} value={r.id}>
                {r.label}
              </option>
            ))}
            <option value="custom">Custom range</option>
          </Select>
          {filters.range === 'custom' && (
            <>
              <Input
                type="date"
                aria-label="From (UTC)"
                className="w-36"
                value={filters.start ?? ''}
                max={filters.end ?? undefined}
                onChange={(e) => update({ start: e.target.value })}
              />
              <span className="pb-1.5 text-ink-3">–</span>
              <Input
                type="date"
                aria-label="To (UTC, inclusive)"
                className="w-36"
                value={filters.end ?? ''}
                min={filters.start ?? undefined}
                onChange={(e) => update({ end: e.target.value })}
              />
            </>
          )}
        </>
      )}
      {show.includes('project') && (
        <Select
          aria-label="Project"
          className="w-44"
          value={filters.project ?? ''}
          onChange={(e) => update({ project: e.target.value || null })}
        >
          <option value="">All projects</option>
          {(projects.data ?? []).map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </Select>
      )}
      {show.includes('provider') && (
        <Select
          aria-label="Provider"
          className="w-40"
          value={filters.provider ?? ''}
          onChange={(e) => update({ provider: e.target.value || null, model: null })}
        >
          <option value="">All providers</option>
          {(providers.data ?? []).map((p) => (
            <option key={p.id} value={p.slug}>
              {p.display_name}
            </option>
          ))}
        </Select>
      )}
      {show.includes('model') && (
        <Select
          aria-label="Model"
          className="w-52"
          value={filters.model ?? ''}
          onChange={(e) => update({ model: e.target.value || null })}
        >
          <option value="">All models</option>
          {visibleModels.map((m) => (
            <option key={m.id} value={m.id}>
              {m.ref}
            </option>
          ))}
        </Select>
      )}
    </div>
  )
}

/** Project picker for project-scoped pages (datasets, runs, prompts, experiments, keys). */
export function ProjectPicker() {
  const { filters, update } = useFilters()
  const { orgId } = useOrg()
  const projects = useProjects(orgId)
  return (
    <Select
      aria-label="Project"
      className="w-52"
      value={filters.project ?? ''}
      onChange={(e) => update({ project: e.target.value || null })}
    >
      <option value="" disabled>
        Choose a project
      </option>
      {(projects.data ?? []).map((p) => (
        <option key={p.id} value={p.id}>
          {p.name}
        </option>
      ))}
    </Select>
  )
}

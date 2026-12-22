import { useEffect } from 'react'

import { useProjects } from './queries'
import { useFilters } from './useFilters'
import { useOrg } from './useOrg'

/**
 * The project a project-scoped page works in: the ``project`` filter, or the first project of
 * the organization when none is chosen yet (written back to the URL so it sticks).
 */
export function useCurrentProject(): { projectId: string | null; loading: boolean; none: boolean } {
  const { orgId } = useOrg()
  const projects = useProjects(orgId)
  const { filters, update } = useFilters()
  const list = projects.data ?? []
  const valid = filters.project && list.some((p) => p.id === filters.project)
  const first = list[0]?.id ?? null

  useEffect(() => {
    if (!projects.isSuccess) return
    if (!valid && first) update({ project: first })
  }, [projects.isSuccess, valid, first, update])

  return {
    projectId: valid ? filters.project : null,
    loading: projects.isPending,
    none: projects.isSuccess && list.length === 0,
  }
}

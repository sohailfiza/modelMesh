import { useQuery } from '@tanstack/react-query'

import { api } from '../services/api'
import type { Model, Page, Project, Provider } from '../types/api'

export function useProjects(orgId: string | null, includeArchived = false) {
  return useQuery({
    queryKey: ['projects', orgId, includeArchived],
    queryFn: () =>
      api.get<Page<Project>>(`/admin/v1/orgs/${orgId}/projects`, {
        limit: 200,
        include_archived: includeArchived,
      }),
    enabled: Boolean(orgId),
    select: (p) => p.data,
  })
}

export function useModels() {
  return useQuery({
    queryKey: ['models'],
    queryFn: () => api.get<Model[]>('/admin/v1/models'),
    staleTime: 60_000,
  })
}

export function useProviders() {
  return useQuery({
    queryKey: ['providers'],
    queryFn: () => api.get<Provider[]>('/admin/v1/providers'),
    staleTime: 60_000,
  })
}

export function orgPath(orgId: string, rest = ''): string {
  return `/admin/v1/orgs/${orgId}${rest}`
}

export function projectPath(orgId: string, projectId: string, rest = ''): string {
  return `/admin/v1/orgs/${orgId}/projects/${projectId}${rest}`
}

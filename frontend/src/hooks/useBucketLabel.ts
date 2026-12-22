import { day, shortId } from '../lib/format'
import type { GroupBy, UsageRow } from '../types/api'
import { useProjects } from './queries'
import { useOrgId } from './useOrg'

/** Human label for an analytics bucket (day, month, model, provider, project or API key). */
export function useBucketLabel(): (row: UsageRow, group: GroupBy) => string {
  const orgId = useOrgId()
  const projects = useProjects(orgId)
  const names = new Map((projects.data ?? []).map((p) => [p.id, p.name]))
  return (row, group) => {
    if (row.bucket === null) return group === 'api_key' ? 'No key (internal)' : 'Unknown'
    if (group === 'day') return day(row.bucket)
    if (group === 'month') return row.bucket.slice(0, 7)
    if (group === 'model') return row.label ?? row.bucket
    if (group === 'project') return names.get(row.bucket) ?? shortId(row.bucket)
    if (group === 'api_key') return `key …${shortId(row.bucket)}`
    return row.bucket
  }
}

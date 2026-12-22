import { useQuery } from '@tanstack/react-query'
import { createContext, useCallback, useContext, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import { api } from '../services/api'
import { useMe } from '../services/auth'
import type { Organization, Role } from '../types/api'

const STORAGE_KEY = 'modelmesh.org'
const RANK: Record<Role, number> = { viewer: 0, developer: 1, admin: 2, owner: 3 }

interface OrgContextValue {
  orgs: Organization[]
  org: Organization | null
  orgId: string | null
  role: Role | null
  isPlatformAdmin: boolean
  /** True when the user holds at least ``min`` in the selected organization (platform admins do). */
  can: (min: Role) => boolean
  select: (id: string) => void
  loading: boolean
}

const OrgContext = createContext<OrgContextValue | null>(null)

export function OrgProvider({ children }: { children: ReactNode }) {
  const me = useMe()
  const [selected, setSelected] = useState<string | null>(() => localStorage.getItem(STORAGE_KEY))
  const query = useQuery({
    queryKey: ['orgs'],
    queryFn: () => api.get<Organization[]>('/admin/v1/orgs'),
  })
  const orgs = useMemo(() => query.data ?? [], [query.data])
  const org = orgs.find((o) => o.id === selected) ?? orgs[0] ?? null
  const isPlatformAdmin = me.user.is_platform_admin
  const role = org?.role ?? null

  const select = useCallback((id: string) => {
    localStorage.setItem(STORAGE_KEY, id)
    setSelected(id)
  }, [])

  const can = useCallback(
    (min: Role) => isPlatformAdmin || (role !== null && RANK[role] >= RANK[min]),
    [isPlatformAdmin, role],
  )

  const value = useMemo(
    () => ({
      orgs,
      org,
      orgId: org?.id ?? null,
      role,
      isPlatformAdmin,
      can,
      select,
      loading: query.isPending,
    }),
    [orgs, org, role, isPlatformAdmin, can, select, query.isPending],
  )
  return <OrgContext.Provider value={value}>{children}</OrgContext.Provider>
}

export function useOrg(): OrgContextValue {
  const ctx = useContext(OrgContext)
  if (!ctx) throw new Error('useOrg must be used inside OrgProvider')
  return ctx
}

/** The selected organization id; pages under the org guard can rely on it being set. */
export function useOrgId(): string {
  const { orgId } = useOrg()
  if (!orgId) throw new Error('No organization selected')
  return orgId
}

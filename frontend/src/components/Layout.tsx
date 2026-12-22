import { Suspense, useEffect, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router'

import { filterSearch } from '../hooks/useFilters'
import { useOrg } from '../hooks/useOrg'
import { useAuth, useMe } from '../services/auth'
import { Button, EmptyState, Select, Spinner } from './ui'

export const NAV: { group: string; items: { to: string; label: string }[] }[] = [
  { group: '', items: [{ to: '/', label: 'Overview' }] },
  {
    group: 'Analytics',
    items: [
      { to: '/usage', label: 'Usage' },
      { to: '/cost', label: 'Cost' },
      { to: '/requests', label: 'Request logs' },
    ],
  },
  {
    group: 'Tenancy',
    items: [
      { to: '/organizations', label: 'Organizations' },
      { to: '/projects', label: 'Projects' },
      { to: '/api-keys', label: 'API keys' },
    ],
  },
  {
    group: 'Gateway',
    items: [
      { to: '/providers', label: 'Providers' },
      { to: '/models', label: 'Model registry' },
      { to: '/routing', label: 'Routing policies' },
      { to: '/budgets', label: 'Budgets & limits' },
    ],
  },
  {
    group: 'Evaluation',
    items: [
      { to: '/datasets', label: 'Datasets' },
      { to: '/eval-runs', label: 'Evaluation runs' },
      { to: '/comparisons', label: 'Model comparisons' },
    ],
  },
  {
    group: 'Optimize',
    items: [
      { to: '/experiments', label: 'Experiments' },
      { to: '/prompts', label: 'Prompts' },
    ],
  },
  {
    group: 'System',
    items: [
      { to: '/system-health', label: 'System health' },
      { to: '/settings', label: 'Settings' },
    ],
  },
]

type Theme = 'system' | 'light' | 'dark'
const THEME_KEY = 'modelmesh.theme'

function useTheme(): [Theme, (t: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(
    () => (localStorage.getItem(THEME_KEY) as Theme | null) ?? 'system',
  )
  useEffect(() => {
    const root = document.documentElement
    if (theme === 'system') root.removeAttribute('data-theme')
    else root.setAttribute('data-theme', theme)
    localStorage.setItem(THEME_KEY, theme)
  }, [theme])
  return [theme, setTheme]
}

export function Layout() {
  const { orgs, org, select, loading } = useOrg()
  const { logout } = useAuth()
  const me = useMe()
  const location = useLocation()
  const [theme, setTheme] = useTheme()
  const carry = filterSearch(new URLSearchParams(location.search))
  // Organization-independent pages render without an organization.
  const orgFree = ['/organizations', '/providers', '/models', '/system-health', '/settings'].includes(
    location.pathname,
  )

  return (
    <div className="flex h-full">
      <aside className="flex w-56 shrink-0 flex-col border-r border-line bg-surface">
        <div className="flex items-center gap-2 px-4 py-4">
          <img src="/favicon.svg" alt="" className="size-6" />
          <span className="text-base font-semibold">ModelMesh</span>
        </div>
        <div className="px-3 pb-3">
          <label htmlFor="org-picker" className="mb-1 block text-xs text-ink-2">
            Organization
          </label>
          <Select
            id="org-picker"
            value={org?.id ?? ''}
            onChange={(e) => select(e.target.value)}
            disabled={orgs.length === 0}
          >
            {orgs.length === 0 && <option value="">None yet</option>}
            {orgs.map((o) => (
              <option key={o.id} value={o.id}>
                {o.name}
              </option>
            ))}
          </Select>
        </div>
        <nav className="flex-1 overflow-y-auto px-2 pb-4" aria-label="Main">
          {NAV.map((g) => (
            <div key={g.group || 'root'} className="mt-3 first:mt-0">
              {g.group && (
                <div className="px-2 pb-1 text-[11px] font-medium uppercase tracking-wide text-ink-3">
                  {g.group}
                </div>
              )}
              {g.items.map((item) => (
                <NavLink
                  key={item.to}
                  to={{ pathname: item.to, search: carry }}
                  end={item.to === '/'}
                  className={({ isActive }) =>
                    `block rounded-md px-2 py-1.5 text-sm ${
                      isActive
                        ? 'bg-surface-2 font-medium text-ink'
                        : 'text-ink-2 hover:bg-surface-2 hover:text-ink'
                    }`
                  }
                >
                  {item.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="border-t border-line px-3 py-3 text-xs">
          <div className="truncate text-ink" title={me.user.email}>
            {me.user.email}
          </div>
          <div className="mt-0.5 text-ink-3">
            {me.user.is_platform_admin ? 'Platform admin' : (org?.role ?? 'No role')}
          </div>
          <div className="mt-2 flex flex-col gap-1.5">
            <Select
              aria-label="Theme"
              className="h-7 w-full text-xs"
              value={theme}
              onChange={(e) => setTheme(e.target.value as Theme)}
            >
              <option value="system">Theme: system</option>
              <option value="light">Theme: light</option>
              <option value="dark">Theme: dark</option>
            </Select>
            <Button size="sm" variant="ghost" className="justify-start px-1" onClick={() => void logout()}>
              Sign out
            </Button>
          </div>
        </div>
      </aside>
      <main className="min-w-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-7xl px-6 py-6">
          {loading ? (
            <Spinner />
          ) : !org && !orgFree ? (
            <EmptyState title="No organization yet">
              Create an organization on the Organizations page to start sending traffic.
            </EmptyState>
          ) : (
            <Suspense fallback={<Spinner />}>
              <Outlet />
            </Suspense>
          )}
        </div>
      </main>
    </div>
  )
}

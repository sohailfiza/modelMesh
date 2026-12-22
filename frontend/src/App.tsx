import { lazy } from 'react'
import { Navigate, Route, Routes } from 'react-router'

import { Layout } from './components/Layout'
import { Spinner } from './components/ui'
import { OrgProvider } from './hooks/useOrg'
import { LoginPage } from './pages/Login'
import { useAuth } from './services/auth'

// Pages load on demand so the sign-in screen does not pay for charts and editors.
const ApiKeysPage = lazy(() => import('./pages/ApiKeys').then((m) => ({ default: m.ApiKeysPage })))
const BudgetsPage = lazy(() => import('./pages/Budgets').then((m) => ({ default: m.BudgetsPage })))
const ComparisonsPage = lazy(() => import('./pages/Comparisons').then((m) => ({ default: m.ComparisonsPage })))
const CostPage = lazy(() => import('./pages/Cost').then((m) => ({ default: m.CostPage })))
const DatasetsPage = lazy(() => import('./pages/Datasets').then((m) => ({ default: m.DatasetsPage })))
const EvalRunDetailPage = lazy(() => import('./pages/EvalRuns').then((m) => ({ default: m.EvalRunDetailPage })))
const EvalRunsPage = lazy(() => import('./pages/EvalRuns').then((m) => ({ default: m.EvalRunsPage })))
const ExperimentsPage = lazy(() => import('./pages/Experiments').then((m) => ({ default: m.ExperimentsPage })))
const ModelsPage = lazy(() => import('./pages/Models').then((m) => ({ default: m.ModelsPage })))
const OrganizationsPage = lazy(() => import('./pages/Organizations').then((m) => ({ default: m.OrganizationsPage })))
const OverviewPage = lazy(() => import('./pages/Overview').then((m) => ({ default: m.OverviewPage })))
const ProjectsPage = lazy(() => import('./pages/Projects').then((m) => ({ default: m.ProjectsPage })))
const PromptsPage = lazy(() => import('./pages/Prompts').then((m) => ({ default: m.PromptsPage })))
const ProvidersPage = lazy(() => import('./pages/Providers').then((m) => ({ default: m.ProvidersPage })))
const RequestLogsPage = lazy(() => import('./pages/RequestLogs').then((m) => ({ default: m.RequestLogsPage })))
const RoutingPage = lazy(() => import('./pages/Routing').then((m) => ({ default: m.RoutingPage })))
const SettingsPage = lazy(() => import('./pages/Settings').then((m) => ({ default: m.SettingsPage })))
const SystemHealthPage = lazy(() => import('./pages/SystemHealth').then((m) => ({ default: m.SystemHealthPage })))
const UsagePage = lazy(() => import('./pages/Usage').then((m) => ({ default: m.UsagePage })))

export function App() {
  const { state } = useAuth()
  if (state.status === 'loading') {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner label="Restoring session" />
      </div>
    )
  }
  if (state.status === 'anonymous') return <LoginPage />
  return (
    <OrgProvider>
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<OverviewPage />} />
          <Route path="usage" element={<UsagePage />} />
          <Route path="cost" element={<CostPage />} />
          <Route path="requests" element={<RequestLogsPage />} />
          <Route path="organizations" element={<OrganizationsPage />} />
          <Route path="projects" element={<ProjectsPage />} />
          <Route path="api-keys" element={<ApiKeysPage />} />
          <Route path="providers" element={<ProvidersPage />} />
          <Route path="models" element={<ModelsPage />} />
          <Route path="routing" element={<RoutingPage />} />
          <Route path="budgets" element={<BudgetsPage />} />
          <Route path="datasets" element={<DatasetsPage />} />
          <Route path="eval-runs" element={<EvalRunsPage />} />
          <Route path="eval-runs/:runId" element={<EvalRunDetailPage />} />
          <Route path="comparisons" element={<ComparisonsPage />} />
          <Route path="experiments" element={<ExperimentsPage />} />
          <Route path="prompts" element={<PromptsPage />} />
          <Route path="system-health" element={<SystemHealthPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </OrgProvider>
  )
}

import { useMemo } from "react"
import type { ReactNode } from "react"
import { Navigate, Route, Routes, useLocation } from "react-router"
import { CommandPalette } from "@/app/layout/CommandPalette"
import { KeyboardShortcuts } from "@/app/layout/KeyboardShortcuts"
import { Sidebar } from "@/app/layout/Sidebar"
import { ProjectWorkspace } from "./ProjectWorkspace"
import { ProjectsPage } from "@/features/projects"
import { QuotaAnalytics } from "@/features/quota"
import { SettingsView } from "@/features/system-providers"
import { CacheRetrievalPolicySection } from "@/features/system-cache"
import { SystemModelsPage } from "@/features/system-models"
import { SystemStoragePage } from "@/features/system-storage"
import { SystemUpdatesPage } from "@/features/system-updates"
import { AccountPage } from "@/features/auth"
import { KeysPoolsPage } from "@/features/vault"
import { ToastContainer } from "@/components/common/ToastContainer"
import { useAuth } from "@/domains/auth"
import { ProjectScopeProvider, SYSTEM_PERMISSIONS, hasPermission, useProjectsOptional } from "@/domains/projects"
import {
  LEGACY_GLOBAL_REDIRECTS,
  LEGACY_SECTION_PATHS,
  TAB_PATHS,
  legacyKeysDestination,
  projectIdFromPath,
  workspaceRoutes,
  type TabId,
} from "./routes"
import { WorkspaceAccessGate } from "./WorkspaceAccessGate"
import { WorkspaceLanding } from "./WorkspaceLanding"
import { WorkspaceRouteGate } from "./WorkspaceRouteGate"

function routeElements(accountId: string, canManageTeams: boolean): Record<TabId, ReactNode> {
  return {
    quotas: <QuotaAnalytics />,
    settings: <SettingsView />,
    models: <SystemModelsPage />,
    storage: <SystemStoragePage modelsPath={TAB_PATHS.models} renderCachePolicy={(reloadToken) => <CacheRetrievalPolicySection modelsPath={TAB_PATHS.models} reloadToken={reloadToken} />} />,
    updates: <SystemUpdatesPage />,
    projects: (
      <WorkspaceAccessGate>
        <ProjectsPage />
      </WorkspaceAccessGate>
    ),
    account: <AccountPage />,
    accountKeys: <KeysPoolsPage key={accountId} canManageTeams={canManageTeams} />,
  }
}

/**
 * Route gate and project scope of the workspace.
 *
 * Every gate reads effective permissions: global routes the system access
 * descriptor, project sections the project access descriptor. The project
 * scope sits above the sidebar and the page, keyed by `accountId:projectId`
 * from the URL, so both read one access state. `/` and unknown paths land on
 * the last valid project, else the project list; the former global
 * section paths land on that project's section. Retired global pages and
 * provider credentials tabs redirect to their replacement pages.
 */
export function DashboardShell() {
  const { account } = useAuth()
  const { systemAccess } = useProjectsOptional()
  const { pathname, search } = useLocation()
  const keysDestination = legacyKeysDestination(pathname, search)
  const accountId = account?.id ?? ""
  const canManageTeams = hasPermission(systemAccess, SYSTEM_PERMISSIONS.poolsManage)
  const elements = useMemo(() => routeElements(accountId, canManageTeams), [accountId, canManageTeams])

  return (
    <div
      className="flex min-h-screen flex-row font-sans"
      style={{ background: "var(--surface)", color: "var(--text)" }}
    >
      <ProjectScopeProvider accountId={accountId} projectId={projectIdFromPath(pathname)}>
        <Sidebar />
        <CommandPalette />
        <KeyboardShortcuts />

        <div className="flex min-w-0 flex-1 flex-col">
          <main className="mx-auto flex w-full min-w-0 max-w-[1400px] flex-1 flex-col px-6 py-6 pt-16 sm:px-8 md:pt-6 lg:px-10">
            {keysDestination !== null ? <Navigate to={keysDestination} replace /> : <Routes>
              <Route path="/" element={<WorkspaceLanding />} />
              {Object.entries(LEGACY_GLOBAL_REDIRECTS).map(([path, target]) => (
                <Route key={path} path={path} element={<Navigate to={target} replace />} />
              ))}
              {Object.entries(LEGACY_SECTION_PATHS).map(([path, section]) => (
                <Route key={path} path={path} element={<WorkspaceLanding section={section} />} />
              ))}
              <Route
                path="/p/:projectId/*"
                element={
                  <WorkspaceAccessGate>
                    <ProjectWorkspace accountId={accountId} />
                  </WorkspaceAccessGate>
                }
              />
              {workspaceRoutes.map(({ id, path }) => (
                <Route
                  key={id}
                  path={path}
                  element={<WorkspaceRouteGate id={id}>{elements[id]}</WorkspaceRouteGate>}
                />
              ))}
              <Route path="*" element={<WorkspaceLanding />} />
            </Routes>}
          </main>
        </div>
      </ProjectScopeProvider>

      <ToastContainer />
    </div>
  )
}

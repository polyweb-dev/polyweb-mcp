import type { ReactNode } from "react"
import { Navigate, Route, Routes } from "react-router"
import { useProjectScope } from "@/domains/projects"
import { ActivityPage, ProjectTraceDetails } from "@/features/activity"
import { ProjectPlaygroundPage, ProjectPlaygroundScope } from "@/features/playground"
import type { RenderTraceDetails } from "@/features/playground"
import {
  ProjectApiKeysPage,
  ProjectMembersPage,
  ProjectOverviewPage,
  ProjectScopeGate,
} from "@/features/projects"
import { ProjectProvidersPage } from "@/features/providers"
import type { RenderAddCapacity } from "@/features/providers"
import { ProjectSettingsPage } from "@/features/settings"
import { ProjectUsagePage } from "@/features/usage"
import { AddCapacityDialog } from "@/features/vault"
import { ProjectSectionGate } from "./ProjectSectionGate"
import { PROJECT_SECTIONS, projectPath, type ProjectSectionId } from "./routes"

/** The Playground's View details opens the Activity trace inspector. */
const renderTraceDetails: RenderTraceDetails = (request) => (
  <ProjectTraceDetails
    traceId={request.traceId}
    {...(request.traceId === null ? { reason: request.reason } : {})}
    onClose={request.onClose}
  />
)

/** Project Providers adds capacity through the Keys and pools flow, for this one project. */
const renderAddCapacity: RenderAddCapacity = ({ project, ...request }) => (
  <AddCapacityDialog {...request} project={project} projects={[project]} />
)

/** Page of each registered project section. A new section adds its page here. */
const SECTION_PAGES: Record<ProjectSectionId, (accountId: string) => ReactNode> = {
  overview: () => <ProjectOverviewPage />,
  playground: (accountId) => (
    <ProjectPlaygroundPage accountId={accountId} renderTraceDetails={renderTraceDetails} />
  ),
  activity: (accountId) => <ActivityPage accountId={accountId} />,
  usage: () => <ProjectUsagePage />,
  providers: (accountId) => (
    <ProjectProvidersPage accountId={accountId} renderAddCapacity={renderAddCapacity} />
  ),
  settings: (accountId) => <ProjectSettingsPage accountId={accountId} />,
  members: (accountId) => <ProjectMembersPage accountId={accountId} />,
  apiKeys: (accountId) => <ProjectApiKeysPage accountId={accountId} />,
}

/**
 * Project-scoped subtree of the workspace.
 *
 * The shell's `ProjectScopeProvider` owns the access state of the URL
 * project, so the sidebar and the page share one descriptor. The project
 * playground scope (store and execution) wraps every section, so a section
 * switch keeps an in-flight playground request. The scope and the routes
 * mount with `key={accountId:projectId}`, so a project switch aborts that
 * request and remounts every page — forms, results, drafts and one-time keys
 * of the previous project can never bleed into the next. Each section comes
 * from the registry, behind the access gate and its own permission gate. Unknown sections redirect to the
 * overview, so no account-scoped data renders under a project URL.
 */
export function ProjectWorkspace({ accountId }: { accountId: string }) {
  const { projectId } = useProjectScope()
  const scopeKey = `${accountId}:${projectId}`

  return (
    <ProjectPlaygroundScope key={scopeKey} accountId={accountId} projectId={projectId}>
      <Routes key={scopeKey}>
        {PROJECT_SECTIONS.map(({ id, segment }) => {
          const element = (
            <ProjectScopeGate>
              <ProjectSectionGate section={id}>{SECTION_PAGES[id](accountId)}</ProjectSectionGate>
            </ProjectScopeGate>
          )
          return segment === "" ? (
            <Route key={id} index element={element} />
          ) : (
            <Route key={id} path={segment} element={element} />
          )
        })}
        <Route path="*" element={<Navigate to={projectPath(projectId)} replace />} />
      </Routes>
    </ProjectPlaygroundScope>
  )
}

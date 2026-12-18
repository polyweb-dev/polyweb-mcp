/**
 * Application route table. Workspace route identifiers and the project
 * section registry live here in app routing, not in the visual Sidebar
 * component. Former global paths and their targets live once in
 * `LEGACY_GLOBAL_REDIRECTS`; DashboardShell renders them as redirects.
 *
 * One permission helper serves both the navigation filter and the route gate,
 * so a hidden link and a rejected direct URL can never disagree. Every gate
 * reads an effective-permission descriptor from the API, never a role.
 */
import { PROJECT_PERMISSIONS, SYSTEM_PERMISSIONS, hasPermission } from "@/domains/projects"
import type { PermissionAccess } from "@/domains/projects"
import { LOGIN_PATH } from "@/shared/lib/routes"

export type TabId =
  | "quotas"
  | "settings"
  | "models"
  | "storage"
  | "updates"
  | "projects"
  | "account"
  | "accountKeys"

export const TAB_PATHS: Record<TabId, string> = {
  quotas: "/system/quotas",
  settings: "/system/providers",
  models: "/system/models",
  storage: "/system/storage",
  updates: "/system/updates",
  projects: "/projects",
  account: "/account",
  accountKeys: "/account/keys",
}

/**
 * Former global paths that moved. Each one redirects to its new page.
 */
export const LEGACY_GLOBAL_REDIRECTS: Readonly<Record<string, string>> = {
  "/settings": TAB_PATHS.settings,
  "/usage": TAB_PATHS.quotas,
  "/providers": TAB_PATHS.settings,
  "/system/credentials": TAB_PATHS.accountKeys,
  "/system/capacity": TAB_PATHS.accountKeys,
  "/system/keys": TAB_PATHS.accountKeys,
  "/system/accounts": TAB_PATHS.projects,
  "/admin/users": TAB_PATHS.projects,
  // Cache settings split into Storage (vector store, retrieval policy, capacity) and Models; Storage explains the move.
  "/system/cache": `${TAB_PATHS.storage}?migrated=cache`,
}

/** Resolve former provider credentials tabs before their query strings are dropped. */
export function legacyKeysDestination(pathname: string, search: string): string | null {
  const path = pathname.replace(/\/+$/, "").toLowerCase()
  const tab = new URLSearchParams(search).get("tab")
  if (tab !== "keys" && tab !== "credentials") return null
  const projectSettings = /^(\/p\/[^/]+)\/settings$/i.exec(pathname.replace(/\/+$/, ""))
  if (projectSettings) return `${projectSettings[1]}/providers`
  return ["/settings", "/providers", TAB_PATHS.settings].includes(path) ? TAB_PATHS.accountKeys : null
}

/** Workspace entry: it resolves to the last valid project, else the list. */
export const WORKSPACE_ENTRY_PATH = "/"

/** Projects overview route of the workspace. */
export const PROJECTS_PATH = TAB_PATHS.projects

export interface WorkspaceRoute {
  id: TabId
  path: string
}

export const workspaceRoutes: WorkspaceRoute[] = [
  { id: "quotas", path: TAB_PATHS.quotas },
  { id: "settings", path: TAB_PATHS.settings },
  { id: "models", path: TAB_PATHS.models },
  { id: "storage", path: TAB_PATHS.storage },
  { id: "updates", path: TAB_PATHS.updates },
  { id: "projects", path: TAB_PATHS.projects },
  { id: "account", path: TAB_PATHS.account },
  { id: "accountKeys", path: TAB_PATHS.accountKeys },
]

/**
 * System permissions each global route needs, any of them (any-of); `null`
 * means always open.
 *
 * Quotas and providers read the global control plane, which the
 * backend gates on `system.settings.read`. System Providers also opens with
 * `system.credentials.manage`. Playground and activity live under projects.
 */
const ROUTE_PERMISSIONS: Record<TabId, readonly string[] | null> = {
  projects: null,
  account: null,
  accountKeys: [SYSTEM_PERMISSIONS.vaultManage],
  quotas: [SYSTEM_PERMISSIONS.settingsRead],
  settings: [SYSTEM_PERMISSIONS.settingsRead, SYSTEM_PERMISSIONS.credentialsManage],
  models: [SYSTEM_PERMISSIONS.settingsWrite],
  storage: [SYSTEM_PERMISSIONS.settingsWrite],
  updates: [SYSTEM_PERMISSIONS.settingsWrite],
}

/**
 * Global routes that open the Settings area. The sidebar swaps to the
 * settings navigation (with a way back to the project) on these paths, so the
 * project sidebar never mixes personal and installation pages.
 */
export const SETTINGS_ROUTE_IDS: readonly TabId[] = ["account", "accountKeys", "settings", "quotas", "models", "storage", "updates"]

/** Return whether a path belongs to the Settings area. */
export function isSettingsPath(pathname: string): boolean {
  const path = pathname.replace(/\/+$/, "") || "/"
  return SETTINGS_ROUTE_IDS.some((id) => TAB_PATHS[id] === path)
}

/** Return whether one global route waits for the system access descriptor. */
export function isGatedRoute(id: TabId): boolean {
  return ROUTE_PERMISSIONS[id] !== null
}

/** Return whether the system access descriptor opens one global route. */
export function canAccessRoute(
  id: TabId,
  systemAccess: PermissionAccess | null | undefined
): boolean {
  const permissions = ROUTE_PERMISSIONS[id]
  return (
    permissions === null ||
    permissions.some((permission) => hasPermission(systemAccess, permission))
  )
}

/** Identifier of one project-scoped section. */
export type ProjectSectionId =
  | "overview"
  | "playground"
  | "activity"
  | "usage"
  | "providers"
  | "settings"
  | "members"
  | "apiKeys"

/** Sidebar group of one project section. */
export type ProjectSectionGroup = "use" | "configure"

/** One entry of the project section registry. */
export interface ProjectSection {
  id: ProjectSectionId
  /** Path segment under `/p/:projectId`; `""` is the overview. */
  segment: string
  /** Sidebar label and accessible name of the section link. */
  label: string
  /** Sidebar group: daily work first, configuration second. */
  group: ProjectSectionGroup
  /**
   * Project permissions that open the section, any of them (any-of), from the
   * project access descriptor.
   */
  permissions: readonly string[]
}

/** Project section registry, in sidebar order. */
export const PROJECT_SECTIONS: readonly ProjectSection[] = [
  { id: "overview", segment: "", label: "Overview", group: "use", permissions: [PROJECT_PERMISSIONS.read] },
  {
    id: "playground",
    segment: "playground",
    label: "Playground",
    group: "use",
    permissions: [PROJECT_PERMISSIONS.searchExecute, PROJECT_PERMISSIONS.fetchExecute],
  },
  {
    id: "activity",
    segment: "activity",
    label: "Activity",
    group: "use",
    permissions: [PROJECT_PERMISSIONS.tracesRead],
  },
  { id: "usage", segment: "usage", label: "Usage", group: "use", permissions: [PROJECT_PERMISSIONS.usageRead] },
  {
    id: "providers",
    segment: "providers",
    label: "Providers",
    group: "configure",
    permissions: [PROJECT_PERMISSIONS.providersRead],
  },
  {
    id: "settings",
    segment: "settings",
    label: "General",
    group: "configure",
    permissions: [PROJECT_PERMISSIONS.settingsRead],
  },
  {
    id: "members",
    segment: "members",
    label: "Members",
    group: "configure",
    permissions: [PROJECT_PERMISSIONS.membersRead],
  },
  {
    id: "apiKeys",
    segment: "api-keys",
    label: "API keys",
    group: "configure",
    permissions: [PROJECT_PERMISSIONS.tokensManage],
  },
]

/**
 * Former global paths of sections that moved under projects. Each one
 * redirects to the same section of the validated last project.
 */
export const LEGACY_SECTION_PATHS: Readonly<Record<string, ProjectSectionId>> = {
  "/playground": "playground",
  "/activity": "activity",
  "/routing": "providers",
  "/system/routing": "providers",
}

const PROJECT_UUID_RE =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/

const PROJECT_PREFIX_RE = /^\/p\/([^/]+)(?:\/(.*))?$/

function sectionBySegment(segment: string): ProjectSection | undefined {
  return PROJECT_SECTIONS.find((section) => section.segment === segment)
}

/** Return the workspace path of one project at one registered section. */
export function projectPath(projectId: string, section: ProjectSectionId = "overview"): string {
  const segment = PROJECT_SECTIONS.find((entry) => entry.id === section)?.segment ?? ""
  return segment === "" ? `/p/${projectId}` : `/p/${projectId}/${segment}`
}

/** Return the project id of any `/p/:projectId/...` path, or `null`. */
export function projectIdFromPath(pathname: string): string | null {
  const id = PROJECT_PREFIX_RE.exec(pathname)?.[1]
  return id === undefined || id === "" ? null : id
}

/** Return the project and the registered section of a path, or `null`. */
export function parseProjectPath(
  pathname: string
): { projectId: string; section: ProjectSectionId } | null {
  const match = PROJECT_PREFIX_RE.exec(pathname)
  const projectId = match?.[1]
  if (match === null || projectId === undefined) return null
  const section = sectionBySegment(match[2] ?? "")
  return section === undefined ? null : { projectId, section: section.id }
}

/** Return whether the project access descriptor opens one project section. */
export function canAccessProjectSection(
  id: ProjectSectionId,
  access: PermissionAccess | null | undefined
): boolean {
  const section = PROJECT_SECTIONS.find((entry) => entry.id === id)
  return (
    section !== undefined &&
    section.permissions.some((permission) => hasPermission(access, permission))
  )
}

/**
 * Return whether a return destination belongs to the current route set.
 *
 * A relative path, an unknown path, a protocol-relative URL, and an absolute
 * URL are all rejected, so a login link can never forward the browser to
 * another origin. A project path must name a UUID and a registered section.
 */
export function isInternalPath(value: string | null | undefined): value is string {
  if (!value || !value.startsWith("/") || value.startsWith("//")) return false
  if (Object.values(TAB_PATHS).includes(value)) return true
  if (Object.keys(LEGACY_SECTION_PATHS).includes(value)) return true
  if (Object.keys(LEGACY_GLOBAL_REDIRECTS).includes(value)) return true
  const parsed = parseProjectPath(value)
  return parsed !== null && PROJECT_UUID_RE.test(parsed.projectId)
}

/** Return the login URL that remembers one internal destination, or login. */
export function loginPathFor(pathname: string): string {
  if (!isInternalPath(pathname)) return LOGIN_PATH
  return `${LOGIN_PATH}?returnTo=${encodeURIComponent(pathname)}`
}

/** Return the destination of a validated `returnTo` value, or the workspace entry. */
export function returnDestination(value: string | null | undefined): string {
  return isInternalPath(value) ? value : WORKSPACE_ENTRY_PATH
}

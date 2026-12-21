import { canCreateProjects } from "@/domains/projects"
import type { PermissionAccess, Project } from "@/domains/projects"
import {
  PROJECT_SECTIONS,
  PROJECTS_PATH,
  TAB_PATHS,
  canAccessProjectSection,
  canAccessRoute,
  projectPath,
  type TabId,
} from "../routes"

/** Result group of the command palette, in display order. */
export type CommandGroup = "Actions" | "This project" | "Projects" | "Settings"

export interface CommandItem {
  id: string
  label: string
  group: CommandGroup
  path: string
  /** Extra words that match the query but are not shown. */
  keywords?: string
}

export const COMMAND_GROUP_ORDER: readonly CommandGroup[] = ["Actions", "This project", "Projects", "Settings"]

const SETTINGS_ITEMS: { id: TabId; label: string; keywords: string }[] = [
  { id: "account", label: "Account", keywords: "profile password name" },
  { id: "accountKeys", label: "Provider keys", keywords: "vault pools credentials api key" },
  { id: "settings", label: "Provider catalog", keywords: "system providers failover" },
  { id: "quotas", label: "Quotas", keywords: "limits balance credits" },
  { id: "models", label: "Models", keywords: "embedding rerank reranker decisions systemone classifier llm provider" },
  { id: "storage", label: "Storage", keywords: "database postgres sqlite vector qdrant telemetry otel traces logs" },
  { id: "cache", label: "Cache", keywords: "cached results storage" },
  { id: "updates", label: "Updates", keywords: "upgrade version release" },
]

export interface CommandSources {
  projects: readonly Project[]
  /** The open (or remembered) project and its access, when there is one. */
  project: { id: string; name: string; access: PermissionAccess | null } | null
  systemAccess: PermissionAccess | null | undefined
}

function actionItems({ systemAccess }: CommandSources): CommandItem[] {
  const items: CommandItem[] = []
  if (canCreateProjects(systemAccess)) {
    items.push({ id: "action:new-project", label: "New project", group: "Actions", path: `${PROJECTS_PATH}?new=1`, keywords: "create" })
  }
  if (canAccessRoute("accountKeys", systemAccess)) {
    items.push({ id: "action:add-key", label: "Add provider key", group: "Actions", path: `${TAB_PATHS.accountKeys}?add=1`, keywords: "credential secret vault" })
  }
  return items
}

function projectSectionItems({ project }: CommandSources): CommandItem[] {
  if (project === null) return []
  return PROJECT_SECTIONS.filter((section) => canAccessProjectSection(section.id, project.access)).map((section) => ({
    id: `section:${section.id}`,
    label: section.label,
    group: "This project",
    path: projectPath(project.id, section.id),
    keywords: project.name,
  }))
}

function projectItems({ projects }: CommandSources): CommandItem[] {
  const items: CommandItem[] = [...projects]
    .sort((a, b) => a.name.localeCompare(b.name))
    .map((entry) => ({ id: `project:${entry.id}`, label: entry.name, group: "Projects", path: projectPath(entry.id), keywords: entry.slug }))
  items.push({ id: "project:all", label: "All projects", group: "Projects", path: PROJECTS_PATH })
  return items
}

function settingsItems({ systemAccess }: CommandSources): CommandItem[] {
  return SETTINGS_ITEMS.filter((item) => canAccessRoute(item.id, systemAccess)).map((item) => ({
    id: `settings:${item.id}`,
    label: item.label,
    group: "Settings",
    path: TAB_PATHS[item.id],
    keywords: item.keywords,
  }))
}

/** Every palette entry the caller may open, built from live permissions. */
export function buildCommandItems(sources: CommandSources): CommandItem[] {
  return [...actionItems(sources), ...projectSectionItems(sources), ...projectItems(sources), ...settingsItems(sources)]
}

/**
 * Items matching every word of the query (label, group or keywords), in
 * group order. An empty query returns every item.
 */
export function filterCommands(items: readonly CommandItem[], query: string): CommandItem[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  const matches = items.filter((item) => {
    const haystack = `${item.label} ${item.group} ${item.keywords ?? ""}`.toLowerCase()
    return words.every((word) => haystack.includes(word))
  })
  return COMMAND_GROUP_ORDER.flatMap((group) => matches.filter((item) => item.group === group))
}

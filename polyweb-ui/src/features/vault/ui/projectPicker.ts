/** Placeholder of a project picker: a prompt when there are projects, a dead end only when there are none. */
export function projectPlaceholder(count: number): string {
  return count > 0 ? "Choose a project" : "No available projects"
}

/** The one project to preselect, when a picker offers exactly one. */
export function onlyProjectId(projects: readonly { id: string }[]): string {
  return projects.length === 1 ? (projects[0]?.id ?? "") : ""
}

/**
 * Title of the pool dialog. A pool is how a key reaches a project, so the
 * titles name that outcome rather than the storage object.
 */
export function poolDialogTitle(mode: "edit" | "capacity" | "create", provider: string): string {
  if (mode === "edit") return `Edit ${provider} limits`
  if (mode === "create") return `Share ${provider} key with a project`
  return `Set up ${provider}`
}

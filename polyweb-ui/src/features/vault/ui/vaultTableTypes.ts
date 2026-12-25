import type { VaultProject } from "@/domains/vault"
export type { VaultRow } from "../model/vaultRow"

export type KeyAction = "create" | "rotate" | "settings" | "team" | "delete" | "connect" | "disconnect" | "balance"
export type PoolAction = "edit" | "copy" | "assign" | "unassign" | "delete"

/** Neutral label shown when a pool references a project the caller cannot view. */
export const UNAVAILABLE_PROJECT_LABEL = "Unavailable project"

/** Resolve an authorized project name or return the neutral unavailable label (never a raw UUID). */
export function resolveVaultProjectName(
  projectId: string,
  projects: readonly VaultProject[],
): string {
  return projects.find((project) => project.id === projectId)?.name ?? UNAVAILABLE_PROJECT_LABEL
}

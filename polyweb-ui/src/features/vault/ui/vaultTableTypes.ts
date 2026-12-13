import type { KeyPool, VaultKey, VaultOAuthStatus, VaultProject } from "@/domains/vault"

export type KeyAction = "create" | "rotate" | "settings" | "delete" | "connect" | "disconnect" | "balance"
export type PoolAction = "edit" | "copy" | "assign" | "unassign" | "delete"
export interface VaultRow {
  key: VaultKey
  pools: KeyPool[]
  oauth: VaultOAuthStatus["status"] | null
  /** The balance-only OAuth key folded into this API key row (Parallel). */
  balance?: VaultRow
}

/** Neutral label shown when a pool references a project the caller cannot view. */
export const UNAVAILABLE_PROJECT_LABEL = "Unavailable project"

/** Resolve an authorized project name or return the neutral unavailable label (never a raw UUID). */
export function resolveVaultProjectName(
  projectId: string,
  projects: readonly VaultProject[],
): string {
  return projects.find((project) => project.id === projectId)?.name ?? UNAVAILABLE_PROJECT_LABEL
}

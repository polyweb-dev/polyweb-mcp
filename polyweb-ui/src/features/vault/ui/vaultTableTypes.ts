import type { KeyPool, VaultKey, VaultOAuthStatus } from "@/domains/vault"

export type KeyAction = "create" | "rotate" | "settings" | "delete" | "connect" | "disconnect" | "balance"
export type PoolAction = "edit" | "copy" | "assign" | "unassign" | "delete"
export interface VaultRow {
  key: VaultKey
  pools: KeyPool[]
  oauth: VaultOAuthStatus["status"] | null
  /** The balance-only OAuth key folded into this API key row (Parallel). */
  balance?: VaultRow
}

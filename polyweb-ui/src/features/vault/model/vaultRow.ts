import type { KeyPool, VaultKey, VaultOAuthStatus } from "@/domains/vault"

export interface VaultRow {
  key: VaultKey
  pools: KeyPool[]
  oauth: VaultOAuthStatus["status"] | null
  /** The balance-only OAuth key folded into this API key row (Parallel). */
  balance?: Omit<VaultRow, "balance">
}

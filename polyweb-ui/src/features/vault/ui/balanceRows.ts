import { supportsOAuth } from "@/domains/providers"
import { keyServesCalls } from "@/domains/vault"
import type { VaultRow } from "./vaultTableTypes"

function isBalanceRow(row: VaultRow): boolean {
  return !keyServesCalls(row.key) && supportsOAuth(row.key.provider_type)
}

/**
 * Fold each balance-only OAuth key (Parallel) into the API key row it belongs to, so a provider
 * shows one row per key. The balance key matches its API key by the "<label> balance" name the
 * setup dialogs give it, else by being the provider's only API key. One that matches neither (for
 * example after renaming one of several keys) keeps its own row, so it is never hidden.
 */
export function foldBalanceRows(rows: readonly VaultRow[]): VaultRow[] {
  const paired = new Map<string, VaultRow>()
  const folded = new Set<string>()
  const unpaired = (provider: string) =>
    rows.filter((row) => keyServesCalls(row.key) && row.key.provider_type === provider && !paired.has(row.key.id))
  const pair = (balance: VaultRow, owner: VaultRow | undefined) => {
    if (!owner || folded.has(balance.key.id)) return
    paired.set(owner.key.id, balance)
    folded.add(balance.key.id)
  }
  const balances = rows.filter(isBalanceRow)
  for (const balance of balances) {
    pair(balance, unpaired(balance.key.provider_type).find((row) => `${row.key.label} balance` === balance.key.label))
  }
  for (const balance of balances) {
    const owners = unpaired(balance.key.provider_type)
    pair(balance, owners.length === 1 ? owners[0] : undefined)
  }
  return rows.filter((row) => !folded.has(row.key.id)).map((row) => {
    const balance = paired.get(row.key.id)
    return balance ? { ...row, balance } : row
  })
}

/** Whether a key row can carry a balance connection (an API key of a balance-OAuth provider). */
export function offersBalance(row: VaultRow): boolean {
  return keyServesCalls(row.key) && supportsOAuth(row.key.provider_type)
}

import { supportsOAuth } from "@/domains/providers"
import { balanceLabel, keyServesCalls } from "@/domains/vault"
import type { VaultRow } from "./vaultRow"

/** A balance-only OAuth key with no pools; a pooled OAuth key keeps its own row so its pools stay visible. */
function isBalanceRow(row: VaultRow): boolean {
  return !keyServesCalls(row.key) && supportsOAuth(row.key.provider_type) && row.pools.length === 0
}

/**
 * Fold each balance-only OAuth key (Parallel) into the API key row it belongs to, so a provider
 * shows one row per key. The balance key matches its API key by the balanceLabel() name the
 * setup dialogs give it, else by being the provider's only unpaired API key and only unpaired
 * balance key. One that matches neither keeps its own row, so it is never hidden.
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
    pair(balance, unpaired(balance.key.provider_type).find((row) => balanceLabel(row.key.label) === balance.key.label))
  }
  for (const balance of balances) {
    const provider = balance.key.provider_type
    const owners = unpaired(provider)
    const loose = balances.filter((row) => row.key.provider_type === provider && !folded.has(row.key.id))
    pair(balance, owners.length === 1 && loose.length === 1 ? owners[0] : undefined)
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

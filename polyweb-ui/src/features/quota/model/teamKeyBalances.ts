import type { KeyBalance, KeyStatus } from "./keyBalances"
import type { ProviderCardView } from "./providerCardView"

export interface KeyStatusBadge {
  label: string
  tone: "success" | "warning" | "danger"
}

/**
 * Group keys sharing the same explicit team pool contiguously while keeping
 * standalone keys in their original relative order.
 */
export function orderKeysByTeam(keys: readonly KeyBalance[]): KeyBalance[] {
  const ordered: KeyBalance[] = []
  const placed = new Set<string>()
  for (const key of keys) {
    if (placed.has(key.keyId)) continue
    const teamId = key.teamPoolId ?? null
    if (teamId === null) {
      ordered.push(key)
      placed.add(key.keyId)
      continue
    }
    for (const candidate of keys) {
      if (!placed.has(candidate.keyId) && candidate.teamPoolId === teamId) {
        ordered.push(candidate)
        placed.add(candidate.keyId)
      }
    }
  }
  return ordered
}

/**
 * Row span for one key's Balance cell.
 *
 * Contiguous keys linked to the same team pool share one Balance cell so one
 * shared team balance is rendered once across the team.
 */
export function balanceRowSpan(rows: readonly (KeyBalance | null)[], index: number): number {
  const current = rows[index]
  const teamId = current?.teamPoolId ?? null
  if (teamId === null) return 1
  if (index > 0 && rows[index - 1]?.teamPoolId === teamId) return 0
  let span = 1
  while (index + span < rows.length && rows[index + span]?.teamPoolId === teamId) {
    span += 1
  }
  return span
}

/** Deduplicate refresh calls so each shared team pool syncs once, preferring an active key. */
export function uniqueRefreshTargets(keys: readonly KeyBalance[]): KeyBalance[] {
  const teamIndex = new Map<string, number>()
  const targets: KeyBalance[] = []
  for (const key of keys) {
    const teamId = key.teamPoolId ?? null
    if (teamId === null) {
      targets.push(key)
      continue
    }
    const existingIndex = teamIndex.get(teamId)
    if (existingIndex === undefined) {
      teamIndex.set(teamId, targets.length)
      targets.push(key)
      continue
    }
    const current = targets[existingIndex]
    const currentActive = (current?.keyStatus ?? "active") === "active"
    const candidateActive = (key.keyStatus ?? "active") === "active"
    if (!currentActive && candidateActive) {
      targets[existingIndex] = key
    }
  }
  return targets
}

const STATUS_BADGES: Record<Exclude<KeyStatus, "active">, KeyStatusBadge> = {
  key_limit_exceeded: { label: "Key limit reached", tone: "danger" },
  auth_error: { label: "Auth error", tone: "danger" },
  inactive: { label: "Inactive", tone: "warning" },
}

/** Per-key status badge rendered beside a key label, independent of shared team funds. */
export function keyStatusBadge(providerId: string, key: KeyBalance | null): KeyStatusBadge | null {
  if (key === null) return null
  const status = key.keyStatus ?? "active"
  if (status !== "active") return STATUS_BADGES[status]
  if (providerId === "scrapecreators" || key.teamPoolId != null) {
    return { label: "Active", tone: "success" }
  }
  return null
}

/** Whether a balance pool is confirmed exhausted (HTTP 402 or zero prepaid balance). */
export function isKeyBalanceExhausted(
  providerId: string,
  balance: NonNullable<KeyBalance["balance"]>,
): boolean {
  if (balance.source === "vendor_402") return true
  if (providerId !== "scrapecreators" || balance.remaining === null) return false
  const numeric = Number(balance.remaining)
  return Number.isFinite(numeric) && numeric <= 0
}

/** Whether all keys with balances share one explicit team matching the provider total. */
export function singleTeamCoversPool(keys: readonly KeyBalance[], view: ProviderCardView): boolean {
  const teamIds = new Set(
    keys.map((key) => key.teamPoolId ?? null).filter((id): id is string => id !== null),
  )
  if (teamIds.size !== 1) return false
  const withBalance = keys.filter((key) => key.balance?.remaining != null)
  if (withBalance.length === 0) return false
  if (!withBalance.every((key) => key.teamPoolId != null && teamIds.has(key.teamPoolId))) {
    return false
  }
  const pool = view.auth.aggregate_pool?.remaining
  return pool != null && Number(withBalance[0]?.balance?.remaining) === Number(pool)
}

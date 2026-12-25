import { supportsOAuth, toBackendId } from "@/domains/providers"
import { balanceLabel } from "@/domains/vault"
import type { ManualQuotaScope } from "@/services/api/polywebApi"
import { requestJson } from "@/shared/api/client"

export type KeyStatus = "active" | "key_limit_exceeded" | "auth_error" | "inactive"

export interface KeyAllocation {
  projectId: string
  projectName: string
  poolLabel: string
  budgetLimitUsd: string | null
  budgetUsedUsd: string
  budgetRemainingUsd: string | null
  budgetPeriod: string | null
  rateLimit: number | null
  rateWindowSeconds: number
}

export interface KeyBalance {
  keyId: string
  label: string
  authMode: "api_key" | "oauth" | "keyless"
  oauthConnected: boolean | null
  teamPoolId?: string | null
  teamPoolLabel?: string | null
  keyStatus?: KeyStatus
  allocations?: KeyAllocation[]
  balance: {
    poolId: string | null
    remaining: string | null
    allowance: string | null
    unit: string
    source: string | null
    manualAnchor: boolean
    observedAt: string | null
    stale?: boolean
  } | null
}

function record(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Invalid key balance")
  }
  return value as Record<string, unknown>
}

function text(value: unknown): string {
  if (typeof value !== "string") throw new Error("Invalid key balance")
  return value
}

function optionalText(value: unknown): string | null {
  return value === undefined || value === null ? null : text(value)
}

function optionalBool(value: unknown): boolean {
  if (value === undefined || value === null) return false
  if (typeof value !== "boolean") throw new Error("Invalid key balance")
  return value
}

/** An API or keyless entry carries no OAuth flag; an OAuth key always says whether it is connected. */
function decodeAuth(authMode: unknown, oauthConnected: unknown): Pick<KeyBalance, "authMode" | "oauthConnected"> {
  if ((authMode === "api_key" || authMode === "keyless") && oauthConnected === null) return { authMode, oauthConnected }
  if (authMode === "oauth" && typeof oauthConnected === "boolean") return { authMode, oauthConnected }
  throw new Error("Invalid key balance")
}

const KEY_STATUSES: readonly KeyStatus[] = ["active", "key_limit_exceeded", "auth_error", "inactive"]

function optionalAmount(value: unknown): string | null {
  if (value === undefined || value === null) return null
  if (typeof value === "string") return value
  if (typeof value === "number" && Number.isFinite(value)) return String(value)
  throw new Error("Invalid key balance")
}

function optionalInt(value: unknown): number | null {
  if (value === undefined || value === null) return null
  if (typeof value === "number" && Number.isInteger(value)) return value
  throw new Error("Invalid key balance")
}

function decodeKeyStatus(value: unknown): KeyStatus {
  if (value === undefined || value === null) return "active"
  return typeof value === "string" && (KEY_STATUSES as readonly string[]).includes(value)
    ? (value as KeyStatus)
    : "active"
}

function decodeAllocations(value: unknown): KeyAllocation[] {
  if (!Array.isArray(value)) return []
  return value.map((entry) => {
    const row = record(entry)
    return {
      projectId: text(row.project_id),
      projectName: text(row.project_name),
      poolLabel: text(row.pool_label),
      budgetLimitUsd: optionalAmount(row.budget_limit_usd),
      budgetUsedUsd: optionalAmount(row.budget_used_usd) ?? "0",
      budgetRemainingUsd: optionalAmount(row.budget_remaining_usd),
      budgetPeriod: optionalText(row.budget_period),
      rateLimit: optionalInt(row.rate_limit),
      rateWindowSeconds: optionalInt(row.rate_window_seconds) ?? 60,
    }
  })
}

/** Keep only the safe fields that the quota page displays. */
export function decodeKeyBalances(value: unknown): KeyBalance[] {
  if (!Array.isArray(value)) throw new Error("Invalid key balance list")
  return value.map((item: unknown) => {
    const row = record(item)
    const pool = row.balance === null ? null : record(row.balance)
    const auth = decodeAuth(row.auth_mode, row.oauth_connected)
    const teamPoolId = optionalText(row.team_pool_id)
    const teamPoolLabel = optionalText(row.team_pool_label)
    const keyStatus = decodeKeyStatus(row.key_status)
    const allocations = decodeAllocations(row.allocations)
    return {
      keyId: text(row.key_id),
      label: text(row.label),
      ...auth,
      ...(teamPoolId !== null ? { teamPoolId } : {}),
      ...(teamPoolLabel !== null ? { teamPoolLabel } : {}),
      ...(keyStatus !== "active" ? { keyStatus } : {}),
      ...(allocations.length > 0 ? { allocations } : {}),
      balance: pool === null ? null : {
        poolId: optionalText(pool.pool_id),
        remaining: optionalText(pool.remaining),
        allowance: optionalText(pool.allowance),
        unit: text(pool.native_unit),
        source: optionalText(pool.source),
        manualAnchor: optionalBool(pool.manual_anchor),
        observedAt: optionalText(pool.observed_at),
        ...(optionalBool(pool.stale) ? { stale: true } : {}),
      },
    }
  })
}

export function manualQuotaScopeOf(key: KeyBalance): ManualQuotaScope {
  const poolId = key.balance?.poolId?.match(/#pool:([^#\s]+)$/)?.[1]
  return poolId ? { poolId } : { credentialId: key.keyId }
}

function providerPath(providerId: string): string {
  return `/api/v1/providers/${encodeURIComponent(toBackendId(providerId))}/limits/keys`
}

export async function listKeyBalances(providerId: string, signal: AbortSignal): Promise<KeyBalance[]> {
  return decodeKeyBalances(await requestJson<unknown>(providerPath(providerId), { signal }))
}

export async function syncKeyBalance(providerId: string, keyId: string): Promise<unknown> {
  return requestJson<unknown>(`${providerPath(providerId)}/${encodeURIComponent(keyId)}/sync`, { method: "POST" })
}

/**
 * Show a balance-only OAuth key (Parallel) as the API key it belongs to: one row per key, whose
 * balance and refresh come from the OAuth connection, because the API key reports no usage. The
 * balance key matches by the label the setup dialog gives it; any other key keeps its own row.
 */
export function foldBalanceKeys(providerId: string, keys: readonly KeyBalance[]): KeyBalance[] {
  if (!supportsOAuth(providerId)) return [...keys]
  const apiKeys = keys.filter((key) => key.authMode === "api_key")
  const balances = keys.filter((key) => key.authMode === "oauth")
  const owner = new Map<string, KeyBalance>()
  for (const balance of balances) {
    const match = apiKeys.find((key) => balanceLabel(key.label) === balance.label)
    if (match) owner.set(balance.keyId, match)
  }
  const owners = new Set([...owner.values()].map((key) => key.keyId))
  return keys.flatMap((key) => {
    if (owners.has(key.keyId)) return []
    const apiKey = owner.get(key.keyId)
    return apiKey ? [{ ...key, label: apiKey.label }] : [key]
  })
}

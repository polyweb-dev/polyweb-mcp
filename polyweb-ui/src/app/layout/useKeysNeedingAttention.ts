import { useCallback } from "react"
import { useAuth } from "@/domains/auth"
import { useProjectsOptional } from "@/domains/projects"
import { listVaultKeys } from "@/domains/vault"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { canAccessRoute } from "../routes"

/** Re-read every five minutes, and on window focus, so a fixed key clears the mark. */
const POLL_MS = 300_000

/**
 * How many of the caller's provider keys need attention (a status other than
 * active, the same rule as the "Needs attention" tag on the keys page), or 0
 * when the caller cannot open Provider keys or the read fails.
 */
export function useKeysNeedingAttention(): number {
  const { account } = useAuth()
  const { systemAccess } = useProjectsOptional()
  const enabled = canAccessRoute("accountKeys", systemAccess)
  const load = useCallback((signal: AbortSignal) => listVaultKeys(signal), [])
  const keys = useScopedResource({ scopeKey: `keys-attention:${account?.id ?? ""}`, load, enabled, pollMs: POLL_MS })
  return keys.status === "ready" ? keys.data.filter((key) => key.status !== "active").length : 0
}

/** Accessible name of a nav link that carries the attention mark. */
export function attentionLabel(label: string, count: number): string {
  if (count === 0) return label
  return `${label}, ${count} ${count === 1 ? "key needs" : "keys need"} attention`
}

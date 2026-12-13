import { useState } from "react"
import { getVaultOAuth, keyServesCalls, listVaultKeys } from "@/domains/vault"
import type { VaultKey, VaultProject } from "@/domains/vault"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { BalanceOption } from "./BalanceOption"
import { createBalanceKey } from "./capacityKeys"
import { PoolCapacityDialog } from "./PoolCapacityDialog"
import { VaultOAuthDialog } from "./VaultOAuthDialog"

/** Whether the owner's balance connection for one provider is live, missing, or saved but not connected. */
type BalanceState = { kind: "connected" } | { kind: "missing" } | { kind: "disconnected"; key: VaultKey }

async function balanceState(provider: string, signal: AbortSignal): Promise<BalanceState> {
  const keys = await listVaultKeys(signal)
  const key = keys.find((entry) => entry.provider_type === provider && !keyServesCalls(entry))
  if (!key) return { kind: "missing" }
  const oauth = await getVaultOAuth(key.id, signal).catch(() => null)
  return oauth?.status === "connected" ? { kind: "connected" } : { kind: "disconnected", key }
}

/**
 * A new pool on an existing API key whose provider also offers a balance-only connection (Parallel).
 * When that connection is missing or not connected, the pool form offers it, so the pool and the
 * balance are still set up from one dialog.
 */
export function ExistingKeyCapacityDialog({ item, projects, project, onClose, onSaved }: {
  item: VaultKey
  projects: readonly VaultProject[]
  project?: VaultProject
  onClose: () => void
  onSaved: () => void
}) {
  const [connect, setConnect] = useState(true)
  const [balanceKey, setBalanceKey] = useState<VaultKey>()
  const balance = useScopedResource<BalanceState>({ scopeKey: item.id, load: (signal) => balanceState(item.provider_type, signal) })
  if (balanceKey) return <VaultOAuthDialog keyId={balanceKey.id} onClose={onSaved} onConnected={onSaved} />
  const state = balance.status === "ready" ? balance.data : null
  if (!state || state.kind === "connected") {
    return <PoolCapacityDialog item={item} projects={projects} project={project} onClose={onClose} onSaved={onSaved} />
  }
  const offered = state
  async function poolSaved() {
    if (!connect) return onSaved()
    const key = offered.kind === "disconnected" ? offered.key : await createBalanceKey(item.provider_type, item.label)
    if (key) setBalanceKey(key)
    else onSaved()
  }
  const fields = <>
    <div><p className="fs-label">Key</p><p>{item.label}</p></div>
    <BalanceOption provider={item.provider_type} checked={connect} onChange={setConnect} />
  </>
  return <PoolCapacityDialog item={item} projects={projects} project={project}
    newKey={{ fields, isNew: false, save: () => Promise.resolve(item), submitLabel: connect ? "Create pool and connect" : "Create pool" }}
    onClose={onClose} onSaved={() => void poolSaved()} />
}

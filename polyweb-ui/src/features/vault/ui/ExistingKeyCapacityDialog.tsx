import { useState } from "react"
import { getVaultOAuth, keyServesCalls, listVaultKeys } from "@/domains/vault"
import type { VaultKey, VaultProject } from "@/domains/vault"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { BalanceNotSaved } from "./BalanceNotSaved"
import { BalanceOption } from "./BalanceOption"
import { balanceLabel, createBalanceKey } from "../model/capacityKeys"
import { PoolCapacityDialog } from "./PoolCapacityDialog"
import { VaultOAuthDialog } from "./VaultOAuthDialog"

/** Whether the owner's balance connection for one provider is live, missing, saved but not connected, or unknown. */
type BalanceState =
  | { kind: "connected" } | { kind: "missing" } | { kind: "unknown" } | { kind: "disconnected"; key: VaultKey }

async function balanceState(item: VaultKey, signal: AbortSignal): Promise<BalanceState> {
  const keys = (await listVaultKeys(signal)).filter((entry) => entry.provider_type === item.provider_type && !keyServesCalls(entry))
  if (keys.length === 0) return { kind: "missing" }
  const statuses = await Promise.all(keys.map((key) => getVaultOAuth(key.id, signal).then((oauth) => oauth.status, () => null)))
  if (statuses.includes("connected")) return { kind: "connected" }
  // A status that did not load is not proof the connection is missing, so nothing is offered.
  if (statuses.includes(null)) return { kind: "unknown" }
  return { kind: "disconnected", key: keys.find((key) => key.label === balanceLabel(item.label)) ?? keys[0] }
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
  const [balanceFailed, setBalanceFailed] = useState(false)
  const balance = useScopedResource<BalanceState>({ scopeKey: item.id, load: (signal) => balanceState(item, signal) })
  if (balanceKey) return <VaultOAuthDialog keyId={balanceKey.id} onClose={onSaved} onConnected={onSaved} />
  if (balanceFailed) return <BalanceNotSaved provider={item.provider_type} saved="The pool" onClose={onSaved} />
  // The form opens once the connection state is known, so the balance option never pops in late.
  if (balance.status === "loading") return null
  const state = balance.status === "ready" ? balance.data : { kind: "unknown" as const }
  if (state.kind === "connected" || state.kind === "unknown") {
    return <PoolCapacityDialog item={item} projects={projects} project={project} onClose={onClose} onSaved={() => onSaved()} />
  }
  const offered = state
  async function poolSaved() {
    if (!connect) return onSaved()
    try {
      setBalanceKey(offered.kind === "disconnected" ? offered.key : await createBalanceKey(item.provider_type, item.label))
    } catch {
      setBalanceFailed(true)
    }
  }
  const fields = <>
    <div><p className="fs-label">Key</p><p>{item.label}</p></div>
    <BalanceOption provider={item.provider_type} checked={connect} onChange={setConnect} />
  </>
  return <PoolCapacityDialog item={item} projects={projects} project={project}
    newKey={{ fields, isNew: false, save: () => Promise.resolve(item), submitLabel: connect ? "Create pool and connect" : "Create pool" }}
    onClose={onClose} onSaved={poolSaved} />
}

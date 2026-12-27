import { useState } from "react"
import { Link2, Pencil, Share2, RefreshCw, Trash2, Unlink, Users } from "lucide-react"
import { providerTypeName } from "@/domains/providers"
import type { KeyPool, VaultProject } from "@/domains/vault"
import { keyServesCalls } from "@/domains/vault"
import { KeyRows } from "./KeyRows"
import { offersBalance } from "../model/balanceRows"
import type { KeyAction, PoolAction, VaultRow } from "./vaultTableTypes"
import { HelpTip } from "@/shared/ui/HelpTip"

/** Connect or disconnect the balance folded into an API key row; a missing one is created first. */
function balanceActions(row: VaultRow, onKey: (action: KeyAction, item: VaultRow) => void) {
  if (!offersBalance(row)) return []
  const balance = row.balance
  if (balance?.oauth === "connected") {
    return [{ key: "balance", label: "Disconnect balance", icon: Unlink, onSelect: () => onKey("disconnect", balance) }]
  }
  return [{ key: "balance", label: "Connect balance", icon: Link2, onSelect: () => onKey(balance ? "connect" : "balance", balance ?? row) }]
}

function keyActions(row: VaultRow, onKey: (action: KeyAction, item: VaultRow) => void, canManageTeams: boolean) {
  const item = row.key
  const connected = row.oauth === "connected"
  return [
    // A balance-only OAuth key never serves calls, so it cannot back a project.
    ...(keyServesCalls(item) ? [{ key: "create", label: "Share with a project", icon: Share2, onSelect: () => onKey("create", row) }] : []),
    ...(item.auth_mode === "oauth" || item.auth_mode === "keyless" ? [] : [{ key: "rotate", label: "Rotate key", icon: RefreshCw, onSelect: () => onKey("rotate", row) }]),
    ...(canManageTeams && item.provider_type === "scrapecreators"
      ? [{ key: "team", label: "Team mapping", icon: Users, onSelect: () => onKey("team", row) }]
      : []),
    { key: "settings", label: "Edit key", icon: Pencil, onSelect: () => onKey("settings", row) },
    ...balanceActions(row, onKey),
    ...(item.auth_mode === "oauth" ? [{ key: "oauth", label: connected ? "Disconnect" : "Connect", icon: connected ? Unlink : Link2, onSelect: () => onKey(connected ? "disconnect" : "connect", row) }] : []),
    { key: "delete", label: "Delete key", icon: Trash2, danger: true, onSelect: () => onKey("delete", row) },
  ]
}

/**
 * Keys of the signed-in owner, grouped by provider. Each key lists the
 * projects it serves; expanding a key shows one row per project with its own
 * limits (the pool behind that link).
 */
export function KeysTable({ rows, projects, canManageTeams = false, disabledProviders, onKey, onPool }: {
  rows: VaultRow[]
  projects: VaultProject[]
  canManageTeams?: boolean
  disabledProviders?: ReadonlySet<string>
  onKey: (action: KeyAction, item: VaultRow) => void
  onPool: (action: PoolAction, item: VaultRow, pool: KeyPool) => void
}) {
  const [expanded, setExpanded] = useState<string[]>([])
  const sorted = [...rows].sort((a, b) => providerTypeName(a.key.provider_type).localeCompare(providerTypeName(b.key.provider_type)) || a.key.label.localeCompare(b.key.label))
  return <div className="fs-panel overflow-hidden"><table className="fs-table w-full table-fixed">
    <colgroup><col className="w-[22%]" /><col className="w-[30%]" /><col /><col className="w-[14%]" /><col className="w-12" /></colgroup>
    <thead><tr><th>Provider</th><th>Key</th><th aria-label="Used by">Used by<HelpTip term="Used by">The projects that can call this provider with this key</HelpTip></th><th aria-label="Rate limit">Rate limit<HelpTip term="a rate limit">The most calls this key may make in a time window, shared by every project that uses it</HelpTip></th><th><span className="sr-only">Actions</span></th></tr></thead>
    <tbody>{sorted.map((row) => {
      const open = expanded.includes(row.key.id)
      return <KeyRows key={row.key.id} row={row} open={open} projects={projects} disabledBySystem={disabledProviders?.has(row.key.provider_type) ?? false} actions={keyActions(row, onKey, canManageTeams)}
        onToggle={() => setExpanded(open ? expanded.filter((id) => id !== row.key.id) : [...expanded, row.key.id])}
        onPool={(action, pool) => onPool(action, row, pool)} />
    })}</tbody>
  </table></div>
}

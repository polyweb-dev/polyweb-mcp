import { ChevronRight } from "lucide-react"
import { providerIdentity, providerTypeName } from "@/domains/providers"
import { formatPoolRate } from "@/domains/vault"
import type { KeyPool, VaultProject } from "@/domains/vault"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { OAuthStatusTag } from "@/shared/ui/OAuthStatusTag"
import { RowActionsMenu } from "@/shared/ui/RowActionsMenu"
import { Tag } from "@/shared/ui/Tag"
import { VaultPoolsTable } from "./VaultPoolsTable"
import { BalanceTag } from "./BalanceTag"
import { resolveVaultProjectName } from "./vaultTableTypes"
import type { PoolAction, VaultRow } from "./vaultTableTypes"

export function KeyRows({ row, open, projects, actions, onToggle, onPool }: {
  row: VaultRow
  open: boolean
  projects: VaultProject[]
  actions: Parameters<typeof RowActionsMenu>[0]["actions"]
  onToggle: () => void
  onPool: (action: PoolAction, pool: KeyPool) => void
}) {
  const item = row.key
  const projectIds = [...new Set(row.pools.flatMap((pool) => pool.project_id ? [pool.project_id] : []))]
  const projectNames = [...new Set(projectIds.map((id) => resolveVaultProjectName(id, projects)))]
  return <>
    <tr>
      <td><div className="flex items-center gap-2"><button type="button" aria-label={`Pools of ${item.label}`} aria-expanded={open} onClick={onToggle}><ChevronRight className={`size-4 ${open ? "rotate-90" : ""}`} /></button><ProviderBadge providerId={providerIdentity(item.provider_type).id} name={providerTypeName(item.provider_type)} /></div></td>
      <td>{item.label} {item.auth_mode === "oauth" && <><Tag>OAuth</Tag> <OAuthStatusTag status={row.oauth} /></>} <BalanceTag row={row} /> {item.status !== "active" && <Tag tone="warning">Needs attention</Tag>}</td>
      <td>{row.pools.length} {row.pools.length === 1 ? "pool" : "pools"}</td>
      <td>{item.capacity === null ? <span aria-label="No key rate limit" className="text-[var(--muted)]">—</span> : <span className="tnum text-[var(--muted)]">{formatPoolRate(item.capacity, { short: true })}</span>}</td>
      <td>{projectNames.length ? projectNames.join(", ") : <span className="text-[var(--muted)]">—</span>}</td>
      <td className="w-16 !text-right"><RowActionsMenu label={`Actions for ${item.label}`} actions={actions} /></td>
    </tr>
    {open && <VaultPoolsTable pools={row.pools} projects={projects} onAction={onPool} />}
  </>
}

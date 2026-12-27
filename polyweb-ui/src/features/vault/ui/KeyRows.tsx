import { ChevronRight } from "lucide-react"
import { cn } from "cn"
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

/** "Used by" summary: the first project names and a count of the rest. */
function usedByText(names: readonly string[]): string {
  if (names.length === 0) return "Not used yet"
  if (names.length <= 2) return names.join(", ")
  return `${names.slice(0, 2).join(", ")} +${names.length - 2}`
}

function projectNames(row: VaultRow, projects: readonly VaultProject[]): string[] {
  const ids = [...new Set(row.pools.flatMap((pool) => pool.project_id ? [pool.project_id] : []))]
  return [...new Set(ids.map((id) => resolveVaultProjectName(id, projects)))].sort((a, b) => a.localeCompare(b))
}

/** Kind and health tags of one key, beside its label. */
function keyTags(row: VaultRow, disabledBySystem: boolean) {
  const item = row.key
  return <>
    {item.auth_mode === "keyless" && <Tag>Free tier, no key</Tag>}
    {item.auth_mode === "oauth" && <><Tag>OAuth</Tag> <OAuthStatusTag status={row.oauth} /></>}
    {item.team_pool_label && <Tag>Team: {item.team_pool_label}</Tag>}
    <BalanceTag row={row} />
    {disabledBySystem && <Tag tone="warning">Disabled by system</Tag>}
    {item.status !== "active" && <Tag tone="warning">Needs attention</Tag>}
  </>
}

export function KeyRows({ row, open, projects, disabledBySystem = false, actions, onToggle, onPool }: {
  row: VaultRow
  open: boolean
  projects: VaultProject[]
  disabledBySystem?: boolean
  actions: Parameters<typeof RowActionsMenu>[0]["actions"]
  onToggle: () => void
  onPool: (action: PoolAction, pool: KeyPool) => void
}) {
  const item = row.key
  const names = projectNames(row, projects)
  return <>
    <tr>
      <td><div className="flex items-center gap-2">
        <button type="button" aria-label={`Projects using ${item.label}`} aria-expanded={open} onClick={onToggle}
          className="grid size-6 place-items-center rounded text-[var(--muted)] hover:bg-[var(--raised)] hover:text-[var(--text-strong)]">
          <ChevronRight className={cn("size-4 transition-transform motion-reduce:transition-none", open && "rotate-90")} />
        </button>
        <ProviderBadge providerId={providerIdentity(item.provider_type).id} name={providerTypeName(item.provider_type)} />
      </div></td>
      <td><div className="flex flex-wrap items-center gap-2"><span>{item.label}</span>{keyTags(row, disabledBySystem)}</div></td>
      <td>
        <button type="button" onClick={onToggle} title={names.join(", ")}
          className={cn("text-left hover:underline", names.length === 0 && "text-[var(--muted)]")}>
          {usedByText(names)}
        </button>
      </td>
      <td>{item.capacity === null ? <span aria-label="No key rate limit" className="text-[var(--muted)]">—</span> : <span className="tnum text-[var(--muted)]">{formatPoolRate(item.capacity, { short: true })}</span>}</td>
      <td className="w-16 !text-right"><RowActionsMenu label={`Actions for ${item.label}`} actions={actions} /></td>
    </tr>
    {open && <VaultPoolsTable pools={row.pools} projects={projects} onAction={onPool} />}
  </>
}

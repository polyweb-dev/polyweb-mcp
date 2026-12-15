import { Copy, CornerDownRight, MinusCircle, Pencil, PlusCircle, Trash2 } from "lucide-react"
import { providerTypeName } from "@/domains/providers"
import { formatPoolRate } from "@/domains/vault"
import type { KeyPool, VaultProject } from "@/domains/vault"
import { RowActionsMenu } from "@/shared/ui/RowActionsMenu"
import { Tag } from "@/shared/ui/Tag"
import { PoolBudgetUsage } from "./PoolBudgetUsage"
import { UNAVAILABLE_PROJECT_LABEL } from "./vaultTableTypes"
import type { PoolAction } from "./vaultTableTypes"

/** Project of one pool by name; a project the caller cannot see stays nameless. */
function projectName(pool: KeyPool, projects: readonly VaultProject[]): string | null {
  if (!pool.project_id) return null
  return projects.find((entry) => entry.id === pool.project_id)?.name ?? UNAVAILABLE_PROJECT_LABEL
}

/** True for names Polyweb made up (provider, "<provider> keyless", "<provider> · <project>"). */
function isGeneratedLabel(pool: KeyPool, name: string | null): boolean {
  const provider = providerTypeName(pool.provider_type)
  const label = pool.label.trim()
  return label === "" || label === name || label === provider || label === `${provider} keyless` || label.startsWith(`${provider} · `)
}

function projectCell(name: string | null) {
  if (name === null) return <Tag tone="warning">Unassigned</Tag>
  if (name === UNAVAILABLE_PROJECT_LABEL) return <span className="text-[var(--muted)]">{name}</span>
  return <span className="font-medium text-[var(--text-strong)]">{name}</span>
}

/**
 * The projects one key serves, one row per pool. The project leads; the pool
 * name shows only when it differs, since a pool is how a key reaches a project.
 */
export function VaultPoolsTable({ pools, projects, onAction }: {
  pools: KeyPool[]
  projects: VaultProject[]
  onAction: (action: PoolAction, pool: KeyPool) => void
}) {
  if (pools.length === 0) {
    return <tr><td /><td colSpan={4} className="text-[var(--muted)]">Not used by any project yet. Use “Share with a project” in the key menu</td></tr>
  }
  return <>
    {pools.map((pool) => {
      const name = projectName(pool, projects)
      return <tr key={pool.id} className="bg-[var(--surface)]/40">
        <td><CornerDownRight aria-hidden="true" className="ml-6 size-3.5 text-[var(--muted)]" /></td>
        <td><div className="space-y-1.5">
          <div className="flex items-center gap-2">
            {projectCell(name)}
            {!isGeneratedLabel(pool, name) && <span className="text-[12px] text-[var(--muted)]">{pool.label}</span>}
          </div>
          <PoolBudgetUsage pool={pool} />
        </div></td>
        <td><div className="flex flex-wrap items-center gap-2">
          {pool.operations.map((op) => <Tag key={op}>{op === "search" ? "Search" : "Fetch"}</Tag>)}
        </div></td>
        <td><span className="tnum text-[var(--muted)]">{formatPoolRate(pool.rate, { short: true, operationLimits: pool.operation_limits })}</span></td>
        <td className="w-16 !text-right"><RowActionsMenu label={`Actions for ${pool.label}`} actions={[
          { key: "edit", label: "Edit limits", icon: Pencil, onSelect: () => onAction("edit", pool) },
          { key: "copy", label: "Copy to another project", icon: Copy, onSelect: () => onAction("copy", pool) },
          pool.project_id
            ? { key: "unassign", label: "Remove from project", icon: MinusCircle, onSelect: () => onAction("unassign", pool) }
            : { key: "assign", label: "Assign to project", icon: PlusCircle, onSelect: () => onAction("assign", pool) },
          { key: "delete", label: "Delete limits", icon: Trash2, danger: true, onSelect: () => onAction("delete", pool) },
        ]} /></td>
      </tr>
    })}
  </>
}

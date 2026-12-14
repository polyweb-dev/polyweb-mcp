import type { ProjectPool } from "@/domains/projects"
import { formatCostBudgetUsage, useFreeProvider } from "@/domains/providers"
import { formatPoolRate, operationRate } from "@/domains/vault"
import type { PoolOperation } from "@/domains/vault"
import { identityLabel } from "@/shared/lib/identity"

function budgetText(pool: ProjectPool, free: boolean): string | null {
  if (free) return null
  return pool.budget ? formatCostBudgetUsage(pool.budget, pool.budget_used) : "No budget"
}

/** "Search" or "Fetch" when the pool serves only the other operation. */
function otherOperationLabel(pool: ProjectPool, operation: PoolOperation): string | undefined {
  if (pool.operations.length !== 1 || pool.operations.includes(operation)) return undefined
  return pool.operations[0] === "search" ? "Search" : "Fetch"
}

export function ProjectPoolCell({
  pool,
  operation,
  accountId,
}: {
  pool: ProjectPool | undefined
  operation: PoolOperation
  accountId?: string
}) {
  const free = useFreeProvider(pool?.provider_type ?? "")
  if (!pool) return <span className="text-[var(--muted)]">No pool</span>
  const budget = budgetText(pool, free)
  const rate = formatPoolRate(operationRate(pool.operation_limits?.[operation], pool.rate), { short: true })
  const otherOperation = otherOperationLabel(pool, operation)
  const isSelf = accountId !== undefined && accountId !== "" && pool.owner.user_id === accountId
  return <div title={`Pool: ${pool.label}. Key: ${pool.key_label}. Supplied by ${identityLabel(pool.owner, isSelf)}`}>
    <span className="text-[12px] text-[var(--muted)]">{rate}{budget && ` · ${budget}`}{otherOperation && ` · ${otherOperation} only`}</span>
  </div>
}

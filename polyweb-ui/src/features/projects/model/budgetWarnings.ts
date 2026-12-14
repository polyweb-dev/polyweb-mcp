import type { ProjectPool } from "@/domains/projects"

/** Share of a budget at which the overview starts to warn. */
export const WARN_AT = 0.8

export interface BudgetWarning {
  poolId: string
  providerType: string
  used: number
  limit: number
  period: string
  /** Used share of the budget, 0..1 or more. */
  share: number
}

type BudgetedPool = ProjectPool & { budget: NonNullable<ProjectPool["budget"]> }

/** Keys of this project that have spent at least 80% of their budget, fullest first. */
export function budgetWarnings(pools: readonly ProjectPool[]): BudgetWarning[] {
  return pools
    .filter((pool): pool is BudgetedPool => pool.budget !== null && pool.budget.limit > 0)
    .map((pool) => ({
      poolId: pool.pool_id,
      providerType: pool.provider_type,
      used: pool.budget_used,
      limit: pool.budget.limit,
      period: pool.budget.period,
      share: pool.budget_used / pool.budget.limit,
    }))
    .filter((warning) => warning.share >= WARN_AT)
    .sort((a, b) => b.share - a.share)
}

const PERIOD_WORD: Record<string, string> = { day: "daily ", week: "weekly ", month: "monthly " }

/** "Tavily has used 85% of its $10.00 monthly budget" or "… has reached …". */
export function budgetWarningText(warning: BudgetWarning, providerName: string): string {
  const budget = `$${warning.limit.toFixed(2)} ${PERIOD_WORD[warning.period] ?? ""}budget`
  return warning.share >= 1
    ? `${providerName} has reached its ${budget}. Calls skip it until the budget resets or is raised`
    : `${providerName} has used ${Math.floor(warning.share * 100)}% of its ${budget}`
}

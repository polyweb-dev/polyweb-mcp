import type { ProjectPool } from "@/domains/projects"
import { formatCostTotal } from "@/domains/providers"

/** Percent of a budget at which the overview starts to warn. */
export const WARN_AT_PERCENT = 80

export interface BudgetWarning {
  poolId: string
  providerType: string
  used: number
  limit: number
  period: string
  /** Whole percent of the budget used (a zero cap counts as 100). */
  percent: number
  /** The budget is spent: priced calls skip this key until it resets. */
  reached: boolean
}

type BudgetedPool = ProjectPool & { budget: NonNullable<ProjectPool["budget"]> }

/** Dollars as whole micro-dollars, so 80% of $3.00 is exactly $2.40. */
const micros = (usd: number) => Math.round(usd * 1_000_000)

function toWarning(pool: BudgetedPool): BudgetWarning {
  const used = micros(pool.budget_used)
  const limit = micros(pool.budget.limit)
  // A $0.00 cap blocks every priced call, as the backend and PoolBudgetUsage treat it.
  const percent = limit <= 0 ? 100 : Math.floor((used * 100) / limit)
  return {
    poolId: pool.pool_id,
    providerType: pool.provider_type,
    used: pool.budget_used,
    limit: pool.budget.limit,
    period: pool.budget.period,
    percent,
    reached: limit <= 0 || used >= limit,
  }
}

/** Keys of this project that have spent at least 80% of their budget, fullest first. */
export function budgetWarnings(pools: readonly ProjectPool[]): BudgetWarning[] {
  return pools
    .filter((pool): pool is BudgetedPool => pool.budget !== null)
    .map(toWarning)
    .filter((warning) => warning.percent >= WARN_AT_PERCENT)
    .sort((a, b) => b.percent - a.percent)
}

const PERIOD_WORD: Record<string, string> = { day: "daily ", week: "weekly ", month: "monthly " }

/** "Tavily has used 85% of its $10.00 monthly budget" or "… has reached …". */
export function budgetWarningText(warning: BudgetWarning, providerName: string): string {
  const budget = `${formatCostTotal(warning.limit)} ${PERIOD_WORD[warning.period] ?? ""}budget`
  return warning.reached
    ? `${providerName} has reached its ${budget}. Calls skip it until the budget resets or is raised`
    : `${providerName} has used ${warning.percent}% of its ${budget}`
}

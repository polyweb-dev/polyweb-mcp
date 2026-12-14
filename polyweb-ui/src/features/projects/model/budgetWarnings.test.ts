import { describe, expect, it } from "vitest"
import type { ProjectPool } from "@/domains/projects"
import { budgetWarningText, budgetWarnings } from "./budgetWarnings"

const pool = (id: string, used: number, limit: number | null): ProjectPool => ({
  pool_id: id, label: id, provider_type: "tavily", key_label: "k", owner: { user_id: "u" },
  rate: { limit: null, window_seconds: 60 }, budget: limit === null ? null : { limit, period: "month" },
  budget_used: used, operations: ["search"],
})

describe("budgetWarnings", () => {
  it("warns from 80% on, fullest first, and ignores keys without a budget", () => {
    const warnings = budgetWarnings([pool("a", 7, 10), pool("b", 8.5, 10), pool("c", 12, 10), pool("d", 99, null)])
    expect(warnings.map((warning) => warning.poolId)).toEqual(["c", "b"])
  })

  it("words a used and a reached budget", () => {
    const [reached, near] = budgetWarnings([pool("b", 8.5, 10), pool("c", 10, 10)])
    expect(budgetWarningText(near!, "Tavily")).toBe("Tavily has used 85% of its $10.00 monthly budget")
    expect(budgetWarningText(reached!, "Tavily")).toMatch(/^Tavily has reached its \$10\.00 monthly budget/)
  })
})
